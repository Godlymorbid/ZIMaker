'use strict'
/*
ZIMaker sharing: peer-to-peer libraries of ZIM files over Holepunch (Hyperswarm, Hyperdrive, Protomux).

Started by app/zc/share.py as:  node share.js <folder with node_modules> <state folder>
It reads one JSON command per line on stdin and writes one JSON line per answer or event on stdout:
  {"seq": 1, "cmd": "share", "args": {...}}  ->  {"seq": 1, "ok": true, "result": ...} | {"seq": 1, "ok": false, "error": "..."}
  events: {"event": "downloaded", "path": "...", "title": "..."}, {"event": "log", "message": "..."}

How it works:
- Each ZIMaker has one library: a Hyperdrive whose public key is the share link (zimaker://<key>). It holds a small
  signed catalog, not the ZIM files: /library.json (its name) and for every shared ZIM /zims/<id>.json (title, size,
  ...) and /zims/<id>.hashes (a SHA-256 hash of each 1 MiB chunk). Followers get updates to it as they happen.
- The ZIM files themselves are sent straight from the file on disk over a Protomux channel ("zimaker-files/1"), so a
  shared 90 GB Wikipedia isn't stored a second time. Every chunk that arrives is checked against its hash, and the
  list of hashes against the file's id (SHA-256 of the size and all hashes), which the publisher's catalog signs.
- A file's id names a Hyperswarm topic. Everyone who has the file, or part of it, is on that topic and sends what
  they have, so a popular file comes from many people at once, like BitTorrent. Downloaded files are shared back
  for as long as ZIMaker runs.
*/
const path = require('path')
const fs = require('fs')
const fsp = fs.promises
const crypto = require('crypto')
const readline = require('readline')
const { createRequire } = require('module')

const MODULES = process.argv[2] || __dirname
const STATE_DIR = process.argv[3] || path.join(require('os').homedir(), '.zimaker', 'share')
const req = createRequire(path.join(MODULES, 'index.js'))
const Hyperswarm = req('hyperswarm')
const Corestore = req('corestore')
const Hyperdrive = req('hyperdrive')
const Protomux = req('protomux')
const c = req('compact-encoding')
const b4a = req('b4a')
const IdEnc = req('hypercore-id-encoding')

const CHUNK = 1 << 20              // 1 MiB: a 90 GB file has 90,000 chunks, 2.9 MB of hashes
const PER_PEER = 4                 // chunks asked of one peer at a time
const IN_FLIGHT = 32               // chunks asked for at a time, per download
const REQUEST_TIMEOUT = 30000
const MAX_ITEMS = 2000             // a followed library's catalog is read up to this many ZIMs
const MAX_SIZE = 2 ** 44           // 16 TiB: anything bigger in a catalog is nonsense
const PROTOCOL = 'zimaker-files/1'
const STATE = path.join(STATE_DIR, 'state.json')
const HASHES = path.join(STATE_DIR, 'hashes')

// ---------------------------------------------------------------- small helpers
const sha256 = (...parts) => { const h = crypto.createHash('sha256'); for (const p of parts) h.update(p); return h.digest() }
const fileId = (size, hashes) => sha256(b4a.from('zimaker-file-v1\n' + size + '\n'), hashes).toString('hex')
const fileTopic = id => sha256(b4a.from('zimaker-file-topic-v1\n' + id))
const chunks = size => Math.max(1, Math.ceil(size / CHUNK))
const isId = s => typeof s === 'string' && /^[0-9a-f]{64}$/.test(s)
const send = obj => process.stdout.write(JSON.stringify(obj) + '\n')
const log = message => send({ event: 'log', message })
const debug = process.env.ZIMAKER_SHARE_DEBUG ? (...a) => log(a.join(' ')) : () => {}
const clip = (s, n) => String(s == null ? '' : s).replace(/[\u0000-\u001f\u007f]/g, ' ').slice(0, n)
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

function withTimeout (promise, ms, what) {
  let t
  return Promise.race([promise, new Promise((resolve, reject) => {
    t = setTimeout(() => reject(new Error(what + ' took too long')), ms)
  })]).finally(() => clearTimeout(t))
}

// A file name from someone else's catalog, made safe to save: no folders, no odd characters, ends in .zim
function safeName (name) {
  let s = clip(path.basename(String(name || '')), 150).replace(/[<>:"/\\|?*]/g, '_').replace(/^[.\s]+|[.\s]+$/g, '')
  if (!/\.zim$/i.test(s)) s = (s || 'shared') + '.zim'
  if (/^(con|prn|aux|nul|com\d|lpt\d)(\.|$)/i.test(s)) s = '_' + s
  return s
}

const bits = {
  make: n => new Uint8Array(Math.ceil(n / 8)),
  get: (b, i) => b && i >> 3 < b.length ? (b[i >> 3] & (1 << (i & 7))) !== 0 : false,
  set: (b, i) => { b[i >> 3] |= 1 << (i & 7) },
  count (b, n) { let k = 0; for (let i = 0; i < n; i++) if (bits.get(b, i)) k++; return k }
}

function struct (fields) {   // a compact-encoding for {a, b, ...} from [[name, encoding], ...]
  return {
    preencode (s, m) { for (const [k, e] of fields) e.preencode(s, m[k]) },
    encode (s, m) { for (const [k, e] of fields) e.encode(s, m[k]) },
    decode (s) { const m = {}; for (const [k, e] of fields) m[k] = e.decode(s); return m }
  }
}
const WANT = struct([['id', c.fixed32]])
const HAVE = struct([['id', c.fixed32], ['complete', c.bool], ['bits', c.buffer]])
const REQUEST = struct([['id', c.fixed32], ['index', c.uint]])
const DATA = struct([['id', c.fixed32], ['index', c.uint], ['data', c.buffer]])
const NONE = struct([['id', c.fixed32], ['index', c.uint]])

// ---------------------------------------------------------------- saved state
// files:     id -> {path, size, mtime, title, name, origin: "shared" | "downloaded"}: complete files sent to others
// shared:    ids listed in this ZIMaker's own catalog
// following: link key (hex) -> {added}
// downloads: id -> {lib, dest, part, title, name, size, have (base64 bitfield)}
let state = { name: '', files: {}, shared: [], following: {}, downloads: {} }
let saveTimer = null

function loadState () {
  try {
    const s = JSON.parse(fs.readFileSync(STATE, 'utf8'))
    state = Object.assign(state, s)
  } catch {}
}

function saveState (now) {
  // at most 2 seconds after the first change (not after the last: a busy download changes it constantly)
  if (!now && saveTimer) return
  if (saveTimer) clearTimeout(saveTimer)
  saveTimer = null
  const write = () => {
    for (const [id, d] of Object.entries(state.downloads)) {
      const live = downloads.get(id)
      if (live) d.have = b4a.toString(b4a.from(live.have.buffer, live.have.byteOffset, live.have.byteLength), 'base64')
    }
    const tmp = STATE + '.tmp'
    fs.writeFileSync(tmp, JSON.stringify(state))
    fs.renameSync(tmp, STATE)
  }
  if (now) write()
  else saveTimer = setTimeout(() => { saveTimer = null; try { write() } catch (e) { log('saving the sharing state failed: ' + e.message) } }, 2000)
}

const hashesPath = id => path.join(HASHES, id + '.bin')

// ---------------------------------------------------------------- network
let store, swarm, own
const following = new Map()     // key hex -> {key, drive, name, items, error, loading, discovery}
const downloads = new Map()     // id -> live download
const channels = new Set()      // every peer's open file channel
const topics = new Map()        // file id -> {server, client}
let hashing = null              // {path, done, total} while a file is being hashed

function topicFor (id) {
  // join a file's topic: to send it (server) and, while downloading, also to find people who have it (client)
  const want = { server: true, client: downloads.has(id) }
  const now = topics.get(id)
  if (now && now.client === want.client) return
  topics.set(id, want)
  swarm.join(fileTopic(id), want)
}

function leaveTopic (id) {
  if (!topics.has(id)) return
  topics.delete(id)
  swarm.leave(fileTopic(id)).catch(() => {})
}

function onConnection (conn) {
  conn.on('error', () => {})
  store.replicate(conn)                       // catalogs (Hyperdrive) on this connection...
  const mux = Protomux.from(conn)             // ...and the files, on their own channel beside them
  const ch = mux.createChannel({
    protocol: PROTOCOL,
    onopen () {
      debug('channel open', downloads.size)
      channels.add(ch)
      for (const dl of downloads.values()) ch.want.send({ id: dl.idBuf })
    },
    onclose () {
      channels.delete(ch)
      for (const dl of downloads.values()) dropPeer(dl, ch)
    }
  })
  if (!ch) return                             // already a channel with this peer
  ch.want = ch.addMessage({ encoding: WANT, onmessage: m => onWant(ch, m) })
  ch.have = ch.addMessage({ encoding: HAVE, onmessage: m => onHave(ch, m) })
  ch.request = ch.addMessage({ encoding: REQUEST, onmessage: m => onRequest(ch, m) })
  ch.data = ch.addMessage({ encoding: DATA, onmessage: m => onData(ch, m) })
  ch.none = ch.addMessage({ encoding: NONE, onmessage: m => onNone(ch, m) })
  ch.open()
}

// someone asks what we have of a file
function onWant (ch, m) {
  const id = b4a.toString(m.id, 'hex')
  debug('want', id.slice(0, 8), !!state.files[id], downloads.has(id))
  if (state.files[id] && !state.files[id].missing) ch.have.send({ id: m.id, complete: true, bits: b4a.alloc(0) })
  else if (downloads.has(id)) ch.have.send({ id: m.id, complete: false, bits: b4a.from(downloads.get(id).have) })
}

// someone says what they have of a file we're downloading
function onHave (ch, m) {
  const dl = downloads.get(b4a.toString(m.id, 'hex'))
  debug('have', m.complete, !!dl)
  if (!dl || dl.done) return
  const p = dl.peers.get(ch) || { inflight: 0, got: 0 }
  p.complete = m.complete
  p.bits = m.complete ? null : (m.bits || bits.make(0))
  dl.peers.set(ch, p)
  pump(dl)
}

// someone asks for one chunk: from a complete file, or from one we're still downloading if we have that chunk
async function onRequest (ch, m) {
  const id = b4a.toString(m.id, 'hex')
  debug('request', m.index)
  const f = state.files[id]
  const dl = downloads.get(id)
  let file = null; let size = 0
  if (f && !f.missing) { file = f.path; size = f.size } else if (dl && bits.get(dl.have, m.index)) { file = dl.part; size = dl.size }
  if (!file || m.index >= chunks(size)) return ch.none.send({ id: m.id, index: m.index })
  let fh
  try {
    fh = await fsp.open(file, 'r')
    const len = Math.min(CHUNK, size - m.index * CHUNK)
    const buf = b4a.allocUnsafe(len)
    const { bytesRead } = await fh.read(buf, 0, len, m.index * CHUNK)
    if (bytesRead !== len) throw new Error('short read')
    ch.data.send({ id: m.id, index: m.index, data: buf })
    sent += len
  } catch (e) {
    ch.none.send({ id: m.id, index: m.index })
    if (f && (e.code === 'ENOENT' || e.message === 'short read')) { f.missing = true; saveState() }
  } finally {
    if (fh) await fh.close().catch(() => {})
  }
}

async function onData (ch, m) {
  const dl = downloads.get(b4a.toString(m.id, 'hex'))
  debug('data', m.index, m.data && m.data.length, !!dl)
  if (!dl || dl.done) return
  const asked = dl.inflight.get(m.index)
  if (!asked || asked.ch !== ch) return       // not asked of this peer (or it took too long and went to another)
  dl.inflight.delete(m.index)
  const p = dl.peers.get(ch)
  if (p) p.inflight--
  const expect = Math.min(CHUNK, dl.size - m.index * CHUNK)
  const data = m.data || b4a.alloc(0)
  if (data.length !== expect || !b4a.equals(sha256(data), dl.hashes.subarray(m.index * 32, m.index * 32 + 32))) {
    // wrong data: never ask this peer again for this file
    log(`a peer sent a damaged piece of ${dl.name}; ignoring that peer`)
    dl.bad.add(ch)
    dropPeer(dl, ch)
    dl.retry.push(m.index)
    return pump(dl)
  }
  try {
    await dl.fh.write(data, 0, data.length, m.index * CHUNK)
  } catch (e) {
    dl.retry.push(m.index)
    return failDownload(dl, 'Writing the file failed: ' + e.message)
  }
  if (!bits.get(dl.have, m.index)) { bits.set(dl.have, m.index); dl.count++; received += data.length; dl.window += data.length }
  if (p) p.got += data.length
  debug('stored', m.index, dl.count, '/', dl.n)
  saveState()
  if (dl.count === dl.n) return finish(dl)
  pump(dl)
}

function onNone (ch, m) {
  const dl = downloads.get(b4a.toString(m.id, 'hex'))
  if (!dl) return
  const asked = dl.inflight.get(m.index)
  if (asked && asked.ch === ch) {
    dl.inflight.delete(m.index)
    dl.retry.push(m.index)
    const p = dl.peers.get(ch)
    if (p) { p.inflight--; if (p.bits) p.bits = null; p.complete = false }   // its list was out of date
    if (p) setTimeout(() => ch.want.send({ id: dl.idBuf }), 3000)
  }
  pump(dl)
}

function dropPeer (dl, ch) {
  dl.peers.delete(ch)
  for (const [i, a] of dl.inflight) if (a.ch === ch) { dl.inflight.delete(i); dl.retry.push(i) }
  pump(dl)
}

const peerHas = (p, i) => p.complete || bits.get(p.bits, i)

// ask peers for chunks: retries first, then onwards from the first chunk we don't have
function pump (dl) {
  if (dl.done || dl.error || !dl.fh) return
  for (const [ch, p] of dl.peers) {
    if (dl.bad.has(ch)) continue
    while (p.inflight < PER_PEER && dl.inflight.size < IN_FLIGHT) {
      let pick = -1
      for (let k = 0; k < dl.retry.length; k++) {
        const i = dl.retry[k]
        if (bits.get(dl.have, i) || dl.inflight.has(i)) { dl.retry.splice(k--, 1); continue }
        if (peerHas(p, i)) { pick = i; dl.retry.splice(k, 1); break }
      }
      if (pick < 0) {
        while (dl.cursor < dl.n && bits.get(dl.have, dl.cursor)) dl.cursor++
        for (let i = dl.cursor, steps = 0; i < dl.n && steps < 20000; i++, steps++) {
          if (!bits.get(dl.have, i) && !dl.inflight.has(i) && peerHas(p, i) && !dl.retry.includes(i)) { pick = i; break }
        }
      }
      if (pick < 0) break
      dl.inflight.set(pick, { ch, t: Date.now() })
      p.inflight++
      ch.request.send({ id: dl.idBuf, index: pick })
    }
  }
}

// ---------------------------------------------------------------- own library
async function ownCatalogPut (id) {
  const f = state.files[id]
  const meta = { v: 1, id, name: f.name, title: f.title, description: f.description || '', language: f.language || '',
    size: f.size, chunk: CHUNK, added: f.added || Date.now() }
  await own.put('/zims/' + id + '.hashes', await fsp.readFile(hashesPath(id)))
  await own.put('/zims/' + id + '.json', b4a.from(JSON.stringify(meta)))
}

async function hashFile (file) {
  const st = await fsp.stat(file)
  if (!st.isFile()) throw new Error('Not a file: ' + file)
  const n = chunks(st.size)
  const out = b4a.alloc(n * 32)
  hashing = { path: file, done: 0, total: st.size }
  let i = 0; let buf = []; let have = 0
  try {
    const rs = fs.createReadStream(file, { highWaterMark: CHUNK })
    for await (const piece of rs) {
      buf.push(piece); have += piece.length
      while (have >= CHUNK) {
        const all = b4a.concat(buf)
        sha256(all.subarray(0, CHUNK)).copy(out, i++ * 32)
        buf = [all.subarray(CHUNK)]; have -= CHUNK
      }
      hashing.done += piece.length
    }
    if (have > 0 || i === 0) sha256(b4a.concat(buf)).copy(out, i++ * 32)
  } finally {
    hashing = null
  }
  if (i !== n) throw new Error('The file changed while it was being read')
  return { size: st.size, mtime: st.mtimeMs, hashes: out, id: fileId(st.size, out) }
}

// Share a file: answers at once; the file is read (a minute or more for a big one) one at a time in the background.
// status() shows the progress, and what went wrong in "problems".
let queue = Promise.resolve()
const waiting = []              // paths waiting to be read
const problems = []             // [{path, error}] from sharing files: shown until the next try
function share (args) {
  const file = String(args.path || '')
  if (!path.isAbsolute(file)) throw new Error('Bad path')
  if (waiting.includes(file) || (hashing && hashing.path === file)) return { queued: true }
  const k = problems.findIndex(x => x.path === file)
  if (k >= 0) problems.splice(k, 1)
  waiting.push(file)
  queue = queue.then(() => shareNow(args)).catch(e => problems.push({ path: file, error: e.message }))
    .finally(() => { const i = waiting.indexOf(file); if (i >= 0) waiting.splice(i, 1) })
  return { queued: true }
}

async function shareNow ({ path: file, title, description, language }) {
  const h = await hashFile(file)
  await fsp.mkdir(HASHES, { recursive: true })
  await fsp.writeFile(hashesPath(h.id), h.hashes)
  const old = state.files[h.id]
  state.files[h.id] = { path: file, size: h.size, mtime: h.mtime, name: safeName(path.basename(file)),
    title: clip(title || path.basename(file, '.zim'), 200), description: clip(description, 500),
    language: clip(language, 20), origin: old ? old.origin : 'shared', added: Date.now() }
  if (!state.shared.includes(h.id)) state.shared.push(h.id)
  await ownCatalogPut(h.id)
  topicFor(h.id)
  saveState()
  send({ event: 'shared', id: h.id, path: file })
}

async function unshare ({ id }) {
  state.shared = state.shared.filter(x => x !== id)
  await own.del('/zims/' + id + '.json').catch(() => {})
  await own.del('/zims/' + id + '.hashes').catch(() => {})
  const f = state.files[id]
  if (f && f.origin !== 'downloaded') {   // a downloaded file is still sent to others until "Stop sending" (forget)
    delete state.files[id]
    if (!downloads.has(id)) leaveTopic(id)
  }
  saveState()
  return { ok: true }
}

// stop sending a downloaded (or shared) file to anyone
function forget ({ id }) {
  if (state.shared.includes(id)) return unshare({ id }).then(() => forget({ id }))
  delete state.files[id]
  if (!downloads.has(id)) leaveTopic(id)
  fsp.rm(hashesPath(id), { force: true }).catch(() => {})
  saveState()
  return { ok: true }
}

async function setName ({ name }) {
  state.name = clip(name, 80).trim()
  await own.put('/library.json', b4a.from(JSON.stringify({ v: 1, name: state.name })))
  saveState()
  return { ok: true }
}

// ---------------------------------------------------------------- followed libraries
function parseLink (link) {
  const s = String(link || '').trim().replace(/^zimaker:\/\//i, '').replace(/\/+$/, '')
  try {
    const key = IdEnc.decode(s)
    if (key.length !== 32) throw new Error()
    return key
  } catch {
    throw new Error("That isn't a ZIMaker share link (it starts with zimaker://).")
  }
}

async function follow ({ link }) {
  const key = parseLink(link)
  const hex = b4a.toString(key, 'hex')
  if (b4a.equals(key, own.key)) throw new Error("That's your own library.")
  if (!state.following[hex]) { state.following[hex] = { added: Date.now() }; saveState() }
  await openFollowed(hex)
  return { key: hex }
}

async function openFollowed (hex) {
  if (following.has(hex)) return following.get(hex)
  const f = { key: hex, drive: new Hyperdrive(store.namespace('follow-' + hex), b4a.from(hex, 'hex')), name: '',
    items: [], error: '', loading: true, refreshing: false, again: false }
  following.set(hex, f)
  await f.drive.ready()
  f.discovery = swarm.join(f.drive.discoveryKey, { server: true, client: true })
  f.drive.core.download({ start: 0, end: -1 })   // the whole catalog (it's small), and every change to it
  f.drive.core.on('append', () => refresh(f))
  refresh(f)
  return f
}

async function refresh (f) {
  if (f.refreshing) { f.again = true; return }
  f.refreshing = true
  try {
    do {
      f.again = false
      if (!f.drive.core.length) break           // nothing heard from the publisher yet
      const blobs = await withTimeout(f.drive.getBlobs(), 60000, 'Reading the library')
      if (blobs) blobs.core.download({ start: 0, end: -1 })
      const opts = { wait: true, timeout: 60000 }
      const lib = await f.drive.get('/library.json', opts).catch(() => null)
      try { f.name = clip(JSON.parse(lib).name, 80) } catch { f.name = '' }
      const items = []
      for await (const name of f.drive.readdir('/zims')) {
        if (!/^[0-9a-f]{64}\.json$/.test(name) || items.length >= MAX_ITEMS) continue
        try {
          const m = JSON.parse(await f.drive.get('/zims/' + name, opts))
          const id = name.slice(0, 64)
          if (m.id !== id || !Number.isSafeInteger(m.size) || m.size < 0 || m.size > MAX_SIZE || m.chunk !== CHUNK) continue
          items.push({ id, name: safeName(m.name), title: clip(m.title, 200) || safeName(m.name), description: clip(m.description, 500),
            language: clip(m.language, 20), size: m.size, added: Number(m.added) || 0 })
        } catch {}
      }
      items.sort((a, b) => b.added - a.added)
      f.items = items
      f.error = ''
      f.loading = false
    } while (f.again)
  } catch (e) {
    f.error = e.message
  } finally {
    f.refreshing = false
  }
}

async function unfollow ({ key }) {
  const f = following.get(key)
  delete state.following[key]
  saveState()
  if (f) {
    following.delete(key)
    await swarm.leave(f.drive.discoveryKey).catch(() => {})
    await f.drive.close().catch(() => {})
    await f.drive.purge().catch(() => {})       // its copy of the catalog
  }
  return { ok: true }
}

// ---------------------------------------------------------------- downloads
async function uniqueDest (folder, name) {
  const ext = path.extname(name); const base = name.slice(0, -ext.length)
  for (let k = 1; k < 1000; k++) {
    const p = path.join(folder, k === 1 ? name : `${base} (${k})${ext}`)
    try { await fsp.access(p) } catch { try { await fsp.access(p + '.zimaker-part') } catch { return p } }
  }
  throw new Error('No free file name in ' + folder)
}

async function download ({ key, id, folder }) {
  if (!isId(id)) throw new Error('Bad file id')
  if (state.files[id] && !state.files[id].missing) throw new Error('You already have this ZIM: ' + state.files[id].path)
  if (downloads.has(id)) throw new Error('Already downloading it.')
  const f = following.get(key)
  const item = f && f.items.find(x => x.id === id)
  if (!item) throw new Error("That ZIM isn't in the library any more.")
  const hashes = await f.drive.get('/zims/' + id + '.hashes', { wait: true, timeout: 60000 })
  if (!hashes || hashes.length !== chunks(item.size) * 32 || fileId(item.size, hashes) !== id) {
    throw new Error("This library's list of pieces for the file doesn't match the file.")
  }
  await fsp.mkdir(folder, { recursive: true })
  const dest = await uniqueDest(folder, item.name)
  await fsp.mkdir(HASHES, { recursive: true })
  await fsp.writeFile(hashesPath(id), hashes)
  state.downloads[id] = { lib: key, dest, part: dest + '.zimaker-part', title: item.title, name: item.name,
    description: item.description, language: item.language, size: item.size, have: '' }
  saveState(true)
  await startDownload(id)
  return { id, dest }
}

async function startDownload (id) {
  const d = state.downloads[id]
  const n = chunks(d.size)
  const dl = { id, idBuf: b4a.from(id, 'hex'), size: d.size, n, part: d.part, dest: d.dest, name: d.name, title: d.title,
    have: bits.make(n), count: 0, cursor: 0, peers: new Map(), inflight: new Map(), retry: [], bad: new Set(),
    fh: null, hashes: null, done: false, error: '', window: 0, rate: 0 }
  const saved = d.have ? b4a.from(d.have, 'base64') : null
  if (saved && saved.length === dl.have.length) dl.have.set(saved)
  dl.count = bits.count(dl.have, n)
  downloads.set(id, dl)
  try {
    dl.hashes = await fsp.readFile(hashesPath(id))
    let exists = true
    try { await fsp.access(dl.part) } catch { exists = false }
    if (!exists) { dl.have.fill(0); dl.count = 0 }
    dl.fh = await fsp.open(dl.part, exists ? 'r+' : 'w+')
    if (!exists) await dl.fh.truncate(d.size)
  } catch (e) {
    return failDownload(dl, e.message)
  }
  topicFor(id)
  for (const ch of channels) ch.want.send({ id: dl.idBuf })
  if (dl.count === dl.n) finish(dl)
}

function failDownload (dl, msg) {
  dl.error = msg
  log(`download of ${dl.name} stopped: ${msg}`)
}

async function finish (dl) {
  if (dl.done) return
  dl.done = true
  try {
    debug('finishing', dl.part)
    await dl.fh.sync()
    debug('synced')
    await dl.fh.close()
    debug('closed')
    dl.fh = null
    let dest = dl.dest
    try { await fsp.access(dest); dest = await uniqueDest(path.dirname(dest), path.basename(dest)) } catch {}
    await fsp.rename(dl.part, dest)
    const d = state.downloads[dl.id]
    const st = await fsp.stat(dest)
    state.files[dl.id] = { path: dest, size: dl.size, mtime: st.mtimeMs, name: dl.name, title: dl.title,
      description: d.description || '', language: d.language || '', origin: 'downloaded', added: Date.now() }
    delete state.downloads[dl.id]
    downloads.delete(dl.id)
    saveState(true)
    topicFor(dl.id)             // keep sending it to others, now as a whole file
    send({ event: 'downloaded', id: dl.id, path: dest, title: dl.title })
  } catch (e) {
    dl.done = false
    failDownload(dl, 'Finishing the file failed: ' + e.message)
  }
}

async function cancel ({ id }) {
  const dl = downloads.get(id)
  downloads.delete(id)
  const d = state.downloads[id]
  delete state.downloads[id]
  saveState(true)
  if (dl) { dl.done = true; if (dl.fh) await dl.fh.close().catch(() => {}) }
  if (d) await fsp.rm(d.part, { force: true }).catch(() => {})
  if (!state.files[id]) { leaveTopic(id); fsp.rm(hashesPath(id), { force: true }).catch(() => {}) }
  return { ok: true }
}

async function retry ({ id }) {
  const dl = downloads.get(id)
  if (!dl || !dl.error) return { ok: true }
  if (dl.fh) await dl.fh.close().catch(() => {})
  downloads.delete(id)
  await startDownload(id)
  return { ok: true }
}

// ---------------------------------------------------------------- status
let received = 0; let sent = 0

function status () {
  const fileList = id => {
    const f = state.files[id]
    return { id, title: f.title, name: f.name, size: f.size, path: f.path, missing: !!f.missing, origin: f.origin,
      listed: state.shared.includes(id) }
  }
  return {
    ready: true,
    link: 'zimaker://' + IdEnc.normalize(own.key),
    name: state.name,
    connections: swarm.connections.size,
    hashing: hashing && { path: hashing.path, done: hashing.done, total: hashing.total },
    waiting: waiting.filter(p => !hashing || p !== hashing.path),
    problems,
    sent, received,
    files: Object.keys(state.files).map(fileList),
    following: [...following.values()].map(f => ({
      key: f.key, link: 'zimaker://' + IdEnc.normalize(b4a.from(f.key, 'hex')), name: f.name, error: f.error,
      loading: f.loading, peers: f.drive.core.peers.length,
      items: f.items.map(x => Object.assign({}, x, {
        state: state.files[x.id] && !state.files[x.id].missing ? 'have' : downloads.has(x.id) ? 'downloading' : ''
      }))
    })),
    downloads: [...downloads.values()].map(dl => ({
      id: dl.id, title: dl.title, name: dl.name, size: dl.size, dest: dl.dest, error: dl.error,
      have: Math.min(dl.size, dl.count * CHUNK), peers: [...dl.peers.keys()].filter(ch => !dl.bad.has(ch)).length,
      rate: dl.rate
    }))
  }
}

// ---------------------------------------------------------------- start, commands, stop
async function start () {
  await fsp.mkdir(STATE_DIR, { recursive: true })
  loadState()
  store = new Corestore(path.join(STATE_DIR, 'store'))
  await store.ready()
  const bootstrap = process.env.ZIMAKER_SHARE_BOOTSTRAP
    ? process.env.ZIMAKER_SHARE_BOOTSTRAP.split(',').map(s => { const [host, port] = s.trim().split(':'); return { host, port: +port } })
    : undefined
  swarm = new Hyperswarm({ keyPair: await store.createKeyPair('zimaker-swarm'), bootstrap })
  swarm.on('connection', onConnection)
  swarm.on('error', e => log('network: ' + e.message))

  own = new Hyperdrive(store.namespace('library'))
  await own.ready()
  swarm.join(own.discoveryKey, { server: true, client: false })
  if (!(await own.entry('/library.json'))) await setName({ name: state.name })

  // files shared before: still there, unchanged? (a changed file is no longer sent: its pieces wouldn't match)
  for (const [id, f] of Object.entries(state.files)) {
    try {
      const st = await fsp.stat(f.path)
      f.missing = st.size !== f.size || Math.abs(st.mtimeMs - f.mtime) > 2000
    } catch { f.missing = true }
    if (!f.missing) topicFor(id)
  }
  for (const id of Object.keys(state.downloads)) await startDownload(id).catch(e => log(e.message))
  for (const hex of Object.keys(state.following)) openFollowed(hex).catch(e => log('library ' + hex.slice(0, 8) + ': ' + e.message))

  // every few seconds: requests that went unanswered go to someone else; ask peers again what they have
  let tick = 0
  setInterval(() => {
    tick++
    const now = Date.now()
    for (const dl of downloads.values()) {
      for (const [i, a] of dl.inflight) {
        if (now - a.t > REQUEST_TIMEOUT) {
          dl.inflight.delete(i); dl.retry.push(i)
          const p = dl.peers.get(a.ch); if (p) p.inflight--
        }
      }
      dl.rate = Math.round(dl.window / 5); dl.window = 0
      if (tick % 3 === 0) for (const ch of channels) ch.want.send({ id: dl.idBuf })
      pump(dl)
    }
  }, 5000).unref()

  const commands = { status, share, unshare, forget, setName, follow, unfollow, download, cancel, retry }
  const rl = readline.createInterface({ input: process.stdin })
  rl.on('line', async line => {
    let msg
    try { msg = JSON.parse(line) } catch { return }
    const fn = commands[msg.cmd]
    if (msg.cmd === 'stop') return stop()
    try {
      if (!fn) throw new Error('unknown command ' + msg.cmd)
      send({ seq: msg.seq, ok: true, result: await fn(msg.args || {}) })
    } catch (e) {
      send({ seq: msg.seq, ok: false, error: e.message })
    }
  })
  rl.on('close', stop)       // ZIMaker went away
  send({ event: 'ready', link: 'zimaker://' + IdEnc.normalize(own.key) })
}

let stopping = false
async function stop () {
  if (stopping) return
  stopping = true
  try { saveState(true) } catch {}
  const t = setTimeout(() => process.exit(0), 5000)
  try {
    for (const dl of downloads.values()) if (dl.fh) await dl.fh.close().catch(() => {})
    await swarm.destroy()
    await store.close()
  } catch {}
  clearTimeout(t)
  process.exit(0)
}

process.on('SIGTERM', stop)
process.on('SIGINT', stop)
process.on('uncaughtException', e => { log('error: ' + (e && e.stack || e)) })
process.on('unhandledRejection', e => { log('error: ' + (e && e.stack || e)) })
start().catch(e => { send({ event: 'fatal', error: e.message }); process.exit(1) })
