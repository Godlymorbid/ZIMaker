# ZIMaker

Turns websites, archive.org books, ebooks, documents, emails, pictures, audio and video into ZIM files for Kiwix, and opens ZIM files so you can read and search them. It runs on **Windows** and **Linux**, and in **Docker**.

## About this project

I built ZIMaker with a lot of help from AI, for use at home, mainly so my wife has a simple drag-and-drop way to gather material for home education. I'm sharing it in case it's useful to you too. It comes with no guarantees. If it doesn't suit you, feel free to fork it or build your own (and send it my way).

**The privacy and proxy features haven't been reviewed by a security professional.** If your safety depends on them, get advice for your situation first (see [Privacy and censorship](#privacy-and-censorship) below).

## Install it (or share it)

**Download:** on the [GitHub page](https://github.com/Godlymorbid/ZIMaker), click the green **Code** button, then **Download ZIP**. You get `ZIMaker-main.zip`.

### Windows

1. Unzip the downloaded zip: right-click it and choose **Extract All…**. Don't run the installer from inside the zip; it needs the whole folder.
2. In the extracted folder, double-click **`Install ZIMaker.cmd`**.

The installer:

- checks for WSL (Windows Subsystem for Linux), and offers to turn it on if it's off;
- picks the Linux distribution ZIMaker runs in. If you already have some, it lists the ones that can run it (Ubuntu or Debian work best; Docker's internal one and Alpine can't) and asks which to use, or offers to install a separate Ubuntu next to them. Your default distribution stays the same. If there's none, it offers to install Ubuntu for your account. The choice is remembered (in `distro.txt` in the install folder), so updates don't ask again;
- installs ZIMaker for the current Windows user in `%LOCALAPPDATA%\Programs\ZIMaker` (no administrator rights needed);
- downloads the libraries it needs, about 150 MB;
- adds a **ZIMaker** icon to the desktop and to the Start menu.

Turning on WSL needs administrator approval and a restart. After the restart, run the installer again: it installs Ubuntu (no administrator needed) and asks you to pick a Linux username and password. When you see the Linux prompt, type `exit` and the installer carries on.

ZIMaker updates itself (see **Updates** below). You can also update by running a newer copy's installer over the old one; that also replaces an older install called "ZIM Creator", keeping its job history. To remove ZIMaker, run `Uninstall ZIMaker.cmd` in the install folder. Uninstalling never touches the ZIM files you made. It asks before each of these:

- removing its libraries and job logs inside WSL (Yes by default);
- removing the Linux distribution ZIMaker ran in (No by default). If ZIMaker installed it, answer y; if you had it before ZIMaker, you have to type its name, since this deletes everything in it;
- removing WSL itself from Windows (No by default). This is offered only when no Linux distributions are left (so Docker Desktop's, for example, keeps it), and needs administrator approval and a restart.

Windows may warn about running scripts from a downloaded zip ("Windows protected your PC"). Click **More info → Run anyway**.

Requirements: Windows 10 or 11 with WSL 2. It works on Intel/AMD and ARM PCs. Microsoft Edge is needed for the app window; without it, the app opens in your default browser.

### Linux

1. Unzip the downloaded zip, or clone the repository: `git clone https://github.com/Godlymorbid/ZIMaker`
2. In a terminal, in that folder, run: `sh install.sh`

It installs into your home folder, so it doesn't need root. It downloads the libraries (about 150 MB) and adds **ZIMaker** to your applications menu, a desktop icon where your desktop supports one, and a `zimaker` command.

To remove it, run `sh ~/.local/share/zimaker/uninstall.sh`.

Requirements: Python 3.11 or newer (Ubuntu 24.04, Debian 13, Fedora 39 and later include it), on a 64-bit Intel/AMD or ARM PC. If Chrome, Chromium, Edge or Brave is installed, the app opens in its own window; otherwise it opens in your default browser.

### Docker

For a NAS or home server, or to keep ZIMaker and everything it installs inside a container.

**On a NAS or server** (UGREEN, Synology, QNAP, Unraid, Portainer): one file, and a ready-made image (`ghcr.io/godlymorbid/zimaker`, for Intel/AMD and ARM, rebuilt whenever ZIMaker changes).

1. Open [`docker-compose.nas.yml`](docker-compose.nas.yml) and copy its contents.
2. Create the `data` and `zims` folders it names (or change them to folders of yours).
3. Paste it into a new Project or Stack in your NAS's Docker app and start it.
4. Open `http://<your NAS's address>:8765` in a browser, for example `http://192.168.1.20:8765`.

**On your own computer** (Docker Desktop, or Docker on Linux):

1. Unzip the downloaded zip, or clone the repository: `git clone https://github.com/Godlymorbid/ZIMaker`
2. In a terminal, in that folder, run: `docker compose up -d --build`
3. Open **http://localhost:8765** in any browser. ZIM files are saved to the `zims` folder next to `docker-compose.yml`.

The image is about 1 GB (the libraries, FFmpeg, 7-Zip and LibreOffice); building it yourself takes a few minutes. After that ZIMaker starts with the computer and keeps running.

What is different from the desktop versions:

- **Folders.** ZIMaker only sees the folders listed under `volumes`, and in its window paths are the container's: ZIM files are saved to `/output`. Both files have ready-made lines to uncomment for a watched folder (`/watch`) and for a folder of big files to convert by path (`/input`). Dragging files onto the window works as usual.
- **No Quit, no "Open folder", no browser choice.** It has no window of its own and keeps running without one. Stop it with `docker compose stop`, or from your NAS's container app.
- **Download** (in the Jobs list and under Open a ZIM) saves a copy of a ZIM file on the computer you're using, in your browser's downloads folder. A big download that is interrupted can be resumed by the browser for 12 hours; after that, press Download again.
- **Updates.** **Check for updates** tells you when there's a new version. To install it: on a NAS, pull the image again in your Docker app (or `docker compose pull`, then `docker compose up -d`); on your own computer, `git pull`, then `docker compose up -d --build`. Settings, the Jobs list and your ZIM files are kept.
- **Optional tools** are all part of the image.
- **Who owns the files.** ZIM files belong to whoever owns the folder they are saved in, so there is normally nothing to set. To choose another user, add `PUID` and `PGID` under `environment:`.
- **Who can open it.** ZIMaker has no password. On your own computer, only that computer can open it. On a NAS, anyone on your network can, and can read the folders listed under `volumes`: don't forward its port to the internet. It answers under the computer's address (like `192.168.1.20:8765`) and `localhost`; to open it under a name instead (`nas.lan:8765`), list the name under `environment:` as `ZIMAKER_HOSTS: "nas.lan:8765"`. A NAS's own remote-access link works the same way: a UGREEN NAS opens it as `app-8765-<your NAS>.<region>.ugdocker.link`, which asks for your UGREEN sign-in first; list that name (without `https://` or `/`). If ZIMaker refuses a name, its page and the container's log say which name to add.
- **A proxy on the same computer** (Tor, Psiphon, an I2P router): inside the container, `127.0.0.1` is the container itself. Use the address `host.docker.internal` in ZIMaker's settings, and set that program to accept connections from Docker, not only from 127.0.0.1. Hyphanet and your own IPFS program are only read at 127.0.0.1: for those, on Linux, replace the `ports:` and `extra_hosts:` lines with `network_mode: host`.

To remove it: `docker compose down --rmi local -v`, or delete the project in your NAS's container app. The folder with your ZIM files stays.

## Start it

- **Windows:** double-click the **ZIMaker** icon on the desktop or in the Start menu.
  - To recreate the desktop icon, run `Create desktop shortcut.cmd`.
  - You can also double-click `ZIMaker.vbs` in the install folder.
- **Linux:** open **ZIMaker** from your applications menu, or run `zimaker`.
- **Docker:** open http://localhost:8765 in a browser (it is already running; see **Docker** above).

**Stopping:** close the window, and ZIMaker stops by itself about 2½ minutes later. You can change that in **⚙ Settings → When the window is closed**: 10 minutes, 30 minutes, 1 hour, 4 hours, or never (keep running, handy with a watched folder). If a conversion is still running or waiting, it finishes first and then stops. While you share ZIM files, or send or receive over Tor, it keeps running in the background unless you untick that in the Sharing or OnionShare card (see [Share ZIM files with other people](#share-zim-files-with-other-people) and [Send and receive over Tor (OnionShare)](#send-and-receive-over-tor-onionshare)). The **Quit** button stops it straight away; it asks first if a conversion is running.

## Settings

Click **⚙ Settings** in the top corner.

- **Appearance:** System, Light or Dark. System follows your computer's setting. **Accent color:** pick a swatch or any color with the color picker; button text switches between white and black so it stays readable.
- **Open ZIMaker in:** Automatic, Microsoft Edge, Google Chrome, Brave, Firefox or your default browser. Edge, Chrome and Brave give ZIMaker a window of its own; Firefox opens it in an ordinary window. If the chosen browser isn't installed, ZIMaker uses Edge or the default browser. The choice applies the next time you open ZIMaker.
- **Watched folder:** see **Watched folder** below.
- **Optional tools:** shows whether FFmpeg, 7-Zip and LibreOffice are installed, and the one command that installs the missing ones (see **Optional tools** below).
- **Updates:** turn the automatic update check on or off, or click **Check for updates now**.
- **Profiles:** named sets of defaults. Examples: "Websites" (just the linked page, text only) and "Scanned books" (only pages with pictures, sharper images). Create, duplicate, rename and delete them. Each profile sets:
  - page images
  - one file or combined
  - save folder
  - website page limit and scope
  - **website audio and video:** off by default; when on, playable audio and video on the site (up to 500 MB each) are saved too
  - **image quality:** smaller files (1400 px), balanced (1800 px) or sharper (2400 px). It also sets video quality: 480p, 720p or 1080p
  - **picture detection:** catch more pictures, balanced, or fewer false alarms
- **Connection and privacy:** a proxy for all downloads, private mode, neutral file names and **Clear history now** (see **Privacy and censorship** below).

On the main screen, pick a profile from **Profile** to fill in all the options at once. You can still change options for a single job, or click **Save options to profile** to keep them. Settings are stored in `~/.zimaker/settings.json`, so they survive updates and reinstalls.

## Updates

When it opens, ZIMaker checks this GitHub repository for a newer version, at most every 6 hours. If there is one, a banner offers **Update now**: ZIMaker downloads the latest version, reinstalls it in the background, and the window refreshes by itself in about a minute. It won't update while a conversion is running. To check yourself, go to **⚙ Settings → Updates → Check for updates now**.

The check compares each installed file with the repository, so any change pushed to GitHub counts as an update. No version numbers to bump. The repository it checks is set in `app/update.json`; if you fork ZIMaker, change it there.

If an update doesn't finish, close the window and open ZIMaker again. The log is in `%TEMP%\ZIMaker-update.log` on Windows and `~/.zimaker/update.log` on Linux.

## Troubleshooting

- **Windows:** `Start ZIMaker (with console).cmd` runs the same app with a visible console that shows any errors.
- **Linux:** errors are logged to `~/.zimaker/server.log`.
- **Docker:** `docker compose logs zimaker` shows them. If saving fails with "permission denied", see **Who owns the files** under **Docker**; the log's first line says which user ZIMaker runs as.

## Use it

1. **What to convert**
   - **Drag and drop** files, or links dragged from your browser's address bar or a page, anywhere onto the window.
   - Or paste **web addresses**, one per line: any website, or archive.org books. Click **Check links** to see what each one is.
   - Or click **Choose files…**. For a very large file, paste its path under "Use its path instead" so it isn't copied.
   - You can mix websites, books and files in one job.
2. Pick a **Profile** and a **Save to folder** (a Proton Drive folder works), and click **Build ZIM**. That's all most jobs need.
3. **More options** (folded away; its summary line shows what's set, and it stays open or closed as you leave it):
   - **Page images:**
     - **Only pages with pictures** (the default): for scanned books, every page is text, and the original scan is shown only on pages with an illustration, map, diagram or plate.
     - **Every page as an image**: the scan of every page, with its text underneath.
     - **Text only**: no images anywhere.
   - **Websites:** how many pages to save at most (300 by default), whether to save the whole site or only the section you linked to, and whether to keep the site's JavaScript.
   - **Output:** one ZIM per book, document or site, or **combine** everything into one ZIM with a home page and search across all of it.
   - **Title:** for a combined or single file.

Jobs run one at a time. The Jobs list shows progress, a log, and **Preview** and **Open folder** buttons when a job is done. **Run again** (or **Retry**, after a failure) starts a job over with the same files and options. The window's title shows the progress, and a desktop notification tells you when a job finishes, so you can work in other windows meanwhile (turn it off in **⚙ Settings → Notifications**). Every file is checked with openZIM's `zimcheck` before it's saved (or with libzim's own integrity check, if zimcheck couldn't be installed).

## Watched folder

**⚙ Settings → Watched folder** turns every file that appears in a folder into a ZIM, using the active profile's options. Point it at the folder your browser saves downloads to.

This is the way to use libraries that block automated tools (the Library of Congress, Gallica, HathiTrust, the Biodiversity Heritage Library):

1. Open the book in your browser, including Tor Browser if you need privacy.
2. Use the library's own **Download** button (a PDF, page images or text).
3. ZIMaker picks up the file by itself.

ZIMaker never contacts the library in this case, your browser does, so it's exactly as private as the browser you use.

- Files already in the folder when you turn it on (or switch folders) are left alone. Only new ones are converted.
- Unfinished downloads (`.crdownload`, `.part` and the like) are skipped, and a file is only taken once its size stops changing.
- **Delete each file once its ZIM is made** leaves only the ZIM behind. A file is deleted only after its ZIM was saved without errors.
- ZIMaker remembers which files it has already handled without storing their names, only fingerprints of them.
- It watches while ZIMaker is open.

## Open and preview ZIM files

**Your ZIM files** lists the ZIMs you made and the ones you opened before. To open any other ZIM, drop it onto the window, or paste its path and click **Open**. Each one opens in a viewer window with:

- Back, Forward and Home buttons;
- title suggestions as you type in the search box;
- full-text search (press Enter or click **Search**);
- playable audio and video, with seeking.

The viewer shows the ZIM's pages without running their scripts, so a ZIM from anywhere can't reach ZIMaker or your files. Pages that need JavaScript to work look better in Kiwix.

### Edit a ZIM

Click **Edit** next to any ZIM in **Your ZIM files**, including ones downloaded from Kiwix. ZIM files can't be changed in place, so ZIMaker makes a changed copy, saved to the folder in step 2. The original isn't touched.

- **Details:** a new title, description, language or icon.
- **Make it smaller:** leave out audio and video; recompress pictures as WebP (often halves a picture-heavy ZIM; pictures that wouldn't get smaller are kept); or leave out all pictures for a text-only copy.
- **Clean the pages:** remove the pages' scripts, for ZIMs that show ads, blank pages or "please enable JavaScript" in Kiwix. Things that need scripts, such as some menus, stop working.
- **Remove pages:** tick folders of pages, or list pages and folders by their path inside the ZIM. A removed page is replaced by a short note, so links to it still lead somewhere, and pictures and files in a removed folder are left out.

All of these can be combined in one go. The copy gets its own name in Kiwix's library, so it doesn't replace the original there. ZIMs made by zimit can't be edited, for the same reason they can't be combined.

### Combine ZIM files into one

In **Your ZIM files**, tick two or more ZIMs (any you've made or opened, including ones from Kiwix) and click **Combine into one ZIM**. Give it a title if you like. It's saved to the folder in step 2.

- Each ZIM goes into its own folder inside the new one, behind a new front page that lists them with their icons. Their own links and shortcuts keep working.
- Search covers all of them: the new ZIM gets one search index across everything.
- The originals aren't changed.
- **ZIMs made by zimit** (Kiwix's tool for recording whole websites) can't be combined. They replay the site with code that only works at the top of a ZIM, so ZIMaker says so instead of making a broken file. Open those on their own.
- It copies every page and builds a new search index, so big ZIMs take a while and need about as much free space again. A full Wikipedia would take hours. Pictures that appear in two ZIMs are stored twice.

## Share ZIM files with other people

The **Sharing** card shares ZIMs straight from your computer to other people's ZIMaker, with no server or account in between. It's built on [Holepunch](https://holepunch.to/)'s peer-to-peer libraries (Hyperswarm, Hyperdrive), which find the other computer and connect to it even when both are behind home routers.

1. Click **Turn on sharing**. The first time, ZIMaker downloads what it needs: Node.js (about 30 MB, unless your Linux already has version 20 or newer) and the sharing libraries (about 8 MB). It checks each one against its published checksum.
2. Give your library a name, and press **Share** next to any ZIM in **Your ZIM files**. ZIMaker reads it once to work out a checksum for every piece (a minute or so for a very big ZIM).
3. Click **Copy link** and send the `zimaker://…` link to the people you want to share with, by email, chat or on paper.

To get someone else's ZIMs, paste their link under **Libraries you follow** and click **Follow**. Their list appears once ZIMaker finds a computer that has it, usually within a minute, and updates by itself when they add or remove ZIMs. Click **Download** next to a ZIM: it's saved to the folder in step 2 and added to **Your ZIM files**.

How it behaves:

- **Every piece is checked.** A ZIM is sent in 1 MB pieces, each checked against the list of checksums that the library's owner signed. A damaged or altered piece is thrown away and asked for again from someone else, so a file arrives exactly as it was shared, or not at all.
- **Downloads come from everyone who has the file.** Anyone who downloaded a ZIM sends it on to others while their ZIMaker runs, and a library's list is kept by its followers too. So a popular ZIM downloads faster, and a library stays available when its owner's computer is off, as long as one follower's is on.
- **No second copy.** Shared ZIMs are sent straight from where they are; ZIMaker doesn't copy them anywhere. If you change, move or delete a shared ZIM, it's no longer shared: share it again.
- **Downloads carry on.** If ZIMaker stops part-way, the download carries on where it stopped the next time it runs. ZIMaker doesn't stop by itself while it's downloading something.
- **Runs in the background.** Others can only get your ZIMs while ZIMaker is running. With **Keep running in the background while sharing** ticked (it is, unless you untick it), ZIMaker keeps running and sharing after you close its window, whatever **⚙ Settings → When the window is closed** says. Open ZIMaker from its icon to get back to it, and click **Quit** to stop it. If sharing stops by itself (a crash), ZIMaker starts it again, up to three times in a row; if it keeps failing, ZIMaker stops as usual. Untick the option and ZIMaker stops as usual when the window has been closed for a while (in Docker the container keeps running anyway, so the option isn't shown).
- **Stopping:** **Remove from library** takes a ZIM out of your list (people who already have it can still pass it on). **Stop sending** stops passing on a ZIM you downloaded. **Unfollow** forgets a library; ZIMs you downloaded from it stay. **Turn off sharing** stops all of it; your link stays the same when you turn it on again.

**Privacy:** the people you share with, and anyone who has your link or downloads the same ZIM, can see your computer's internet (IP) address, as with BitTorrent. Sharing doesn't go through the proxy or Tor (see [Privacy and censorship](#privacy-and-censorship)); with a proxy set, ZIMaker asks before turning sharing on. Only the ZIMs you share are visible, and the connections are encrypted. Share only what you have the right to share.

**Sharing doesn't connect?** Most home networks work as they are. If **Your library** keeps saying "connected to 0 computers", or followed libraries never arrive:

- **Windows:** ZIMaker runs in WSL, which by default sits behind a second, inner router of its own, and some home routers then can't be got through. Switch WSL to mirrored networking with the same `.wslconfig` fix as for Tor Browser (under [Getting past blocks](#getting-past-blocks-a-proxy)).
- **Docker:** the container's own network adds the same kind of inner router. Add `network_mode: host` to the `zimaker` service in your compose file (and remove its `ports:` lines, which host networking doesn't use).
- **Networks that block peer-to-peer** (some workplaces, schools and countries) can stop it altogether. Sharing then doesn't work on that network. Sending over Tor (below) usually still works there.

## Send and receive over Tor (OnionShare)

The **OnionShare (over Tor)** card sends and receives files over Tor, the way [OnionShare](https://onionshare.org/) does. You give someone an onion address and a private key; they open the address in [Tor Browser](https://www.torproject.org/download/), which asks for the key. Neither side learns the other's internet (IP) address, nothing needs opening on your router, and without the key nobody can even find the address. It works with OnionShare both ways: the person at the other end can use OnionShare instead of ZIMaker, and ZIMaker can download from OnionShare's addresses.

ZIMaker runs its own Tor for this. It starts when sending, receiving or a download needs it, and stops when none does. Install Tor once (see [Optional tools](#optional-tools)); in Docker it's already there. Connecting to the Tor network takes from a few seconds to a couple of minutes, and a new address can take another minute before it opens in Tor Browser.

**Send ZIM files**

1. Tick the ZIMs to send. The list is **Your ZIM files**.
2. Click **Start sending**. The card shows an **Address** (`http://….onion`) and a **Private key** (52 letters and digits).
3. Give both to the person you're sending to, ideally in two different ways (the address by email and the key by text message, for example). They open the address in Tor Browser, paste the key when it asks, and click each ZIM to download it.

Unlike OnionShare, which by default stops after the first download, ZIMaker keeps sending until you click **Stop sending**. So several people can download, and a download that stops can be resumed. ZIMs are sent as they are, never zipped first, so they need no extra disk space. The card counts finished downloads.

- **Public: no private key needed:** anyone who has the address can download. Off by default.
- **Same address every time** (on by default): the address and key stay the same when you stop and start again, and after ZIMaker restarts. Off: a new address and key each time.
- **New address:** the old address stops working for good (if it reached the wrong person, for example).

**Receive files**

Click **Start receiving** and give the address and key to the people who'll send you files. In Tor Browser they get a page where they choose files and can write a message, like OnionShare's "Receive files" mode. You don't learn who sent them, unless they say so.

- Files are saved in **Save in** (by default `Received over Tor` in the profile's save folder), in a folder per upload named after the date and time. A message is saved with them as `message.txt`.
- ZIM files that arrive are added to **Your ZIM files**.
- **Make ZIMs from the other files that arrive** (on by default): each upload's other files become one ZIM, with the active profile's options, as a job in **Jobs**, like the [watched folder](#watched-folder). These files come from other people and ZIMaker's converters open them (with LibreOffice, FFmpeg and the rest), so leave it on only for people you trust. Off: files are only saved.
- **Public** is off by default: then only people who have the key can send you anything. ZIMaker asks first before you make an upload address public.
- Uploads stop before they would leave less than 300 MB free on the disk.

**Download from an OnionShare address**

Paste an address, and its private key if it has one, and click **Download**. ZIMaker downloads everything shared there into a new folder (`OnionShare` and the start of the address) in the save folder from step 2. ZIM files go to **Your ZIM files**. For other files, click **Make a ZIM from the other files** next to the download. It works with OnionShare's "Share files" addresses (version 2.6 or newer, including shared folders, and the zip it makes of several files, which ZIMaker unpacks) and with other people's ZIMaker. If a download stops, download the same address again: finished files are kept, and the rest carry on where they stopped. OnionShare stops sharing after the first download unless its sender unticks that, so download everything in one go.

**Runs in the background:** with **Keep running in the background while sending or receiving** ticked (it is, unless you untick it), ZIMaker keeps its addresses working after you close the window, whatever **⚙ Settings → When the window is closed** says, until you click **Quit**. If Tor stops unexpectedly, ZIMaker starts it again, up to three times. Downloads in either direction also keep ZIMaker running until they finish.

**Privacy:**

- The address hides where you are, not who you are: anyone with the address (and key) can see the file names, and a ZIM's pages say what it is. Share only what you have the right to share.
- With a proxy set (see [Getting past blocks](#getting-past-blocks-a-proxy)), ZIMaker's Tor connects to the Tor network through it, and if the proxy changes, Tor starts again with the new one. The exception is a proxy that is itself Tor (**Tor Browser** or **Tor service**): Tor can't run through another Tor, so then ZIMaker's Tor connects directly, and the card asks first. Your network can then see that this computer uses Tor, though not what for. If you use Tor Browser with a bridge because Tor is blocked or watched where you are, don't continue.
- ZIMaker keeps Tor's data and the addresses' keys in `~/.zimaker/onion`, readable only by your account. Delete that folder (with ZIMaker stopped) to forget all addresses.

## What it accepts

| Kind | Formats | What you get |
|---|---|---|
| Websites | any http/https address | the site's pages with their styles, fonts and images (without their scripts, unless the profile keeps them); a list of all saved pages |
| Onion sites (Tor) ² | `.onion` addresses | saved like any website, through Tor |
| I2P sites ² | `.i2p` addresses (including `.b32.i2p`) | saved like any website, through your I2P router |
| Hyphanet freesites ² | keys (`USK@…`, `SSK@…`, `CHK@…`, also with `freenet:` in front) or links from your node's gateway | the freesite, every edition of it, read through your own Hyphanet node |
| IPFS ² | `ipfs://` and `ipns://` links, CIDs (`Qm…`, `bafy…`), or links from any IPFS gateway | the site or folder, read through your own IPFS program or a public gateway |
| archive.org books | item links or IDs | OCR text of every page, with printed page numbers and running heads; scans of illustrated pages. Audio items (e.g. LibriVox recordings) become audiobooks |
| Online libraries | a link to a book's page | **Project Gutenberg** and **Standard Ebooks**: the book's EPUB, with illustrations. **Wikisource**: the work, via Wikisource's EPUB export. **OpenStax**: the textbook's PDF. **LibriVox**: the audiobook (MP3 chapters, no FFmpeg needed), plus the book's text when LibriVox links it on Project Gutenberg |
| IIIF libraries | a IIIF manifest link | page scans, with text where the library provides it. Works with many museums and libraries: the Wellcome Collection, Oxford's Bodleian, Stanford, Princeton, e-codices and more |
| Ebooks | EPUB, MOBI, AZW, AZW3, FB2 | the book's own chapters, styles and images, plus a contents page and Previous/Next links |
| Documents | DOCX, ODT, RTF, PPTX, XLSX, CSV, TSV, Markdown, HTML, Jupyter notebooks, LaTeX, reStructuredText, Org, AsciiDoc, Typst, MediaWiki, Textile, txt2tags, Muse, POD, Creole, Djot | converted with Pandoc: split into chapters at headings, with a contents page and the document's pictures |
| Older and other office files ¹ | DOC, XLS, PPT, PPS, WPD, WPS, ABW, HWP, ODS, ODP, ODG, Visio, Publisher, StarOffice and macro/template variants | converted with LibreOffice first, then as above (slides and drawings become pages) |
| Saved web pages | MHT, MHTML | the page with its pictures and styles |
| Email | EML, MBOX | one page per message (newest first), with its pictures; other attachments are listed. Scripts and remote images are removed |
| Plain text | TXT, LOG, NFO | split into chapters (or parts of about 4,000 words) |
| Page-based | PDF, XPS, CBZ comics | the text of each page; page images for illustrated pages (comics and scans without text keep every page as an image) |
| Pictures | JPG, PNG, GIF, WEBP, TIFF, BMP, SVG, HEIC/HEIF, AVIF, ICO, TGA, PSD, JPEG 2000, PCX, PPM | one gallery for all the pictures in a job, a picture per page |
| Video ¹ | MP4, MKV, MOV, AVI, WEBM, WMV, FLV, MPG, TS, 3GP, OGV, VOB and more | WebM (VP9 + Opus) with a poster image, a page per video; `.srt`/`.vtt` subtitles with the same name are added |
| Audio ¹ | MP3, M4A, AAC, WAV, FLAC, OGG, OPUS, WMA, AIFF, M4B and more | MP3 (MP3s are kept as they are), with cover art when the file has it |
| Archives | ZIP, TAR, TAR.GZ, TAR.XZ, TAR.BZ2; 7Z, RAR, CBR, CB7 ¹ | a saved website folder becomes a website; a CHM-style help folder becomes a site; a folder of pictures becomes a gallery; anything else is converted file by file, including archives inside archives |
| Help files ¹ | CHM | the help pages as a website |
| ZIM files | ZIM (your own, or downloaded from Kiwix; not ones made by zimit for editing or combining) | in **Your ZIM files**: [preview](#open-and-preview-zim-files), [edit a copy](#edit-a-zim) (details, smaller, cleaner, pages removed), or [combine several into one](#combine-zim-files-into-one) |

¹ Needs an optional tool (below).
² Needs Tor, I2P, Hyphanet or IPFS running and a setting turned on (IPFS can also use a public gateway): see [Onion, I2P, Hyphanet and IPFS](#onion-i2p-hyphanet-and-ipfs).

**Libraries that block automated tools:** the Library of Congress, Gallica, the Biodiversity Heritage Library and HathiTrust put their sites behind "checking your browser" pages (Cloudflare). ZIMaker doesn't try to get around that. It says so, and you can download the book in your browser and add the file instead. Many of the same books are also on archive.org.

**Not supported:**

- DjVu: convert to PDF first.
- Apple iWork files (Pages, Keynote, Numbers): export them first.
- WARC web archives.

The app says why when you add one of these.

## Optional tools

Video, audio, 7Z/RAR/CBR and CHM, old Office files, and sending over Tor use free tools from your Linux distribution, which ZIMaker doesn't download itself:

| Tool | For |
|---|---|
| FFmpeg | audio and video |
| 7-Zip (and unar) | 7Z, RAR, CBR, CB7, CHM |
| LibreOffice (no-GUI parts) | DOC, XLS, PPT and other office formats |
| Tor | [sending and receiving over Tor](#send-and-receive-over-tor-onionshare) |

Install them once (about 400 MB in all):

- **Windows**, in PowerShell: `wsl -u root -- sh -c "apt-get update && apt-get install -y ffmpeg 7zip unar libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui libreoffice-draw-nogui tor"`
- **Linux** (Debian/Ubuntu): `sudo apt install ffmpeg 7zip unar libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui libreoffice-draw-nogui tor`
- **Docker:** nothing to do; they are part of the image.

**⚙ Settings → Optional tools** shows which are installed and the exact command for your system. If you add a file that needs a missing tool, the job says which one and how to install it.

## Privacy and censorship

ZIMaker can help where websites are blocked or reading them is risky: download once, then read offline, with no repeated visits that could be noticed. But no tool makes this safe on its own. In many places the bigger danger is someone finding the files on a phone or computer, not the download. If you're at real risk, get advice for your own country first. Access Now's free [Digital Security Helpline](https://www.accessnow.org/help/) helps activists, journalists and others at risk.

### Getting past blocks: a proxy

**⚙ Settings → Connection and privacy → Proxy** sends *all* of ZIMaker's downloads through a proxy: websites, archive.org, its own libraries and updates. Pictures that documents link to (via Pandoc or LibreOffice) go through it too.

- **Tor Browser:** start Tor Browser and leave it open, then click **Tor Browser** (SOCKS5, 127.0.0.1:9150).
- **Tor as a service:** click **Tor service** (127.0.0.1:9050).
- **Psiphon:** choose SOCKS5 and enter the SOCKS port that Psiphon's settings show. Set a fixed port there, so it doesn't change.
- **Any other SOCKS5 or HTTP proxy:** enter its address, its port, and a login if it needs one. The password is stored in ZIMaker's settings file, which only your account can read.
- **A VPN** running on your computer covers ZIMaker already, so leave the setting on **No proxy**.

Click **Test connection** to see the address websites will see. Through Tor, it also says it's a Tor exit.

Two rules, on purpose:

- **Fail closed:** with a proxy set, ZIMaker never connects directly. If the proxy stops, downloads fail with a message instead of quietly going around it. The exceptions are ones you turn on yourself, and ZIMaker asks first: **Sharing** connects to other people's computers directly (see [Share ZIM files with other people](#share-zim-files-with-other-people)), and with Tor as the proxy, **OnionShare**'s own Tor connects to the Tor network directly (see [Send and receive over Tor](#send-and-receive-over-tor-onionshare)).
- **No DNS leaks:** with SOCKS5, the proxy looks up website names, so your local network never sees which sites you asked for.

**Windows: Tor Browser or Psiphon can't be reached?** They listen on Windows' own address (127.0.0.1), and ZIMaker runs in WSL, which can't reach that address in its default network mode. To fix it once (Windows 11 22H2 or newer):

1. In your Windows user folder (`C:\Users\you`), create a text file named `.wslconfig` containing:
   ```
   [wsl2]
   networkingMode=mirrored
   ```
2. Run `wsl --shutdown` in PowerShell. This stops all Linux programs in WSL.
3. Open ZIMaker again.

Or run Tor inside WSL instead (`sudo apt install tor`), and use **Tor service**. Where Tor itself is blocked, Tor Browser's built-in bridges (Snowflake, obfs4) or Psiphon usually still get through.

Using Tor or a VPN is itself illegal or watched in some countries, and a well-equipped state can often tell that you're using one, even when it can't see what you're reading.

### Onion, I2P, Hyphanet and IPFS

ZIMaker can save sites that exist only on these networks. Paste the address like any other; one without `http://` gets it added. Without the right program running and set up, ZIMaker refuses the address before connecting, so the name never reaches your network's DNS server or an ordinary proxy. These networks are slow, so ZIMaker uses longer timeouts, makes fewer requests at once, and retries when a connection drops. Expect them to take much longer than ordinary sites.

- **Tor onion sites** (`.onion`): set **Tor Browser** or **Tor service** as the proxy (above). The name is looked up inside Tor.
- **I2P sites** (`.i2p`): install [I2P](https://geti2p.net/) or [i2pd](https://i2pd.website/) and start it. In **⚙ Settings → Connection and privacy**, turn on **I2P sites**. The router's HTTP proxy is normally 127.0.0.1, port 4444 (the same for both). Only `.i2p` addresses go to the router; everything else keeps using the proxy above, or none. **Test I2P** fetches the I2P project's own site through the router. A newly started router needs a few minutes to join the network.
- **Hyphanet freesites** (formerly Freenet): install [Hyphanet](https://www.hyphanet.org/) and start it. In Settings, turn on **Hyphanet**; its gateway port is normally 8888. Paste a key (`USK@…/site/5/`) or a link copied from your node's gateway (`http://127.0.0.1:8888/USK@…`). ZIMaker reads it through your node, saves only that freesite (every edition it links to, not other freesites or the node's own pages), and asks the gateway to hand over files up to 500 MB instead of stopping at its "confirm" page. The node fetches each file from the network first, which can take minutes, and content your node has never seen takes longest. Hyphanet's gateway already filters scripts out of freesites.

- **IPFS**: content is found by what it is (its CID), not by which server holds it, so blocking one server doesn't remove it. Paste an `ipfs://` or `ipns://` link, a CID, or a link from any gateway (`https://ipfs.io/ipfs/…`, `https://….ipfs.dweb.link/…`).
  - **Your own IPFS program (recommended):** install [IPFS Desktop](https://docs.ipfs.tech/install/ipfs-desktop/) (or Kubo) and start it. In Settings, turn on **Read IPFS through my own IPFS program**; its gateway port is normally 8080. ZIMaker reads through it directly, never through the proxy.
  - **A public gateway:** without your own IPFS program, ZIMaker uses a public gateway (dweb.link unless you choose another), through the proxy like any website. The gateway sees what you fetch. Public gateways are being limited or shut down (ipfs.io now serves only browsers), and some networks block them. If a gateway's `<cid>.ipfs.…` addresses are blocked, ZIMaker tries its `/ipfs/<cid>/` addresses instead. That works, but links that start at the site's root may be missing. Turn the public gateway off and ZIMaker refuses IPFS addresses instead.
  - **Test IPFS** checks the gateway with an empty file, which needs nothing from the network.

On Windows, I2P, Hyphanet and IPFS installed on Windows itself need the same `.wslconfig` fix as Tor Browser (above). Or install them inside WSL.

Other overlay networks aren't built in. Networks that work at the system level, such as Yggdrasil or a VPN, need nothing from ZIMaker: if your computer can reach the address, ZIMaker can save it.

### Leaving fewer traces

- **Private mode** (Settings): ZIMaker deletes the Jobs list, with its logs and the web addresses you saved, when it stops. It deletes uploaded copies too, and doesn't remember which ZIMs you opened. **Clear history now** does the same at any time. Jobs that are still running are kept.
- **Neutral file names** (Settings): new ZIMs are saved as `zim-20261029-1.zim` instead of after their title.
- **The viewer:**
  - It never puts a ZIM's title in its address. In private mode, the window title stays "ZIM viewer" too, so your browser's history doesn't list what you read.
  - ZIM pages can't load anything from the internet. A remote picture would tell the network what you're reading.
  - Nothing ZIMaker shows is kept in the browser's cache.

What these settings **don't** hide:

- **Inside a ZIM file:** its title, description and every page still say what it is, whatever the file is called.
- **Outside ZIMaker:** Windows' "Recent files", Kiwix's own history and bookmarks, backups and cloud sync (OneDrive, Google Drive) can all record or copy your files.

### Keeping files safe: encrypt them

The strongest protection is to keep your ZIMs in an encrypted place that only opens with your password. Then set ZIMaker's **Save to folder** to that place.

- **[VeraCrypt](https://veracrypt.io)** (free; Windows, Linux, macOS): creates an encrypted "container" file that opens as a drive. Close it (Dismount) when you're done.
- **BitLocker** (Windows Pro): can encrypt a USB stick or a whole drive.
- **Linux:** encrypt the disk when installing (LUKS), or use VeraCrypt.
- **Phones:** a phone's built-in encryption protects it only while it's locked. Use a strong passcode, not a pattern or 4-digit PIN.

An encrypted container doesn't help while it's open, and some places force people to unlock their devices. For sharing, ZIMs work well on SD cards and USB sticks, which are easy to hide or wipe, and Kiwix reads them offline on phones and computers.

## Notes

- **Websites:** you choose what to save, so a site's `robots.txt` doesn't block it; ZIMaker still waits between pages when the site's `robots.txt` asks it to (Crawl-delay), and slows down when a site says it's busy. It saves audio and video only when the profile's **website audio and video** option is on. Links to pages that weren't saved (past the page limit, or outside the section) still point at the live site. Sites that build their pages with JavaScript (web apps, infinite scroll) may not come out well.
- **Websites and JavaScript:** pages are saved without their scripts by default, so they look the same in Kiwix as in ZIMaker's preview. Kiwix runs a page's scripts, and offline most of a site's scripts fail: ad loaders, "please allow ads" messages, speed-up tools that hold the page back, and blank pages. Pictures that only a script would have loaded ("lazy loading") are saved as ordinary pictures. Content that a script would have revealed is made visible: text that fades in as you scroll (AOS, WOW.js, Animate.css, Elementor), and full-page "loading" covers. What still won't work without scripts: web apps that build the whole page with JavaScript (blank), content loaded on demand (infinite scroll, "Load more", comments), and interactive parts such as sliders, tabs, maps and calculators. For a site that really needs its scripts, tick **Keep the site's JavaScript** under **Websites** on the main screen (or in a profile). Offline, many of those scripts fail anyway, so check the result in the preview. ZIMs made before this change keep their scripts; build them again to get the clean version.
- **archive.org books:**
  - An item that holds several books (a multi-volume set, for example) gives one volume per book.
  - Borrow-only (lending library) items can't be downloaded; the app says so.
  - If archive.org is down or busy (it happens), the app says it couldn't reach archive.org. Try again later.
- **Picture detection** looks for ink on the page that isn't under any word. It catches illustrations, maps, plates and most line drawings. Covers and endpapers usually count as pictures. A very faint or tiny diagram can be missed.
- **Big scan sets take a while.** A 1,000-page volume downloads about 1–3.5 GB of scans, which are deleted once the ZIM is built.
- **Broken ebooks:** if an ebook refers to files it doesn't contain (common in real-world ebooks), those references are repaired or removed, so the ZIM has no broken links.
- **Where its files live:** libraries, job logs and temporary files are in `~/.zimaker` (inside WSL on Windows; in Docker, settings and job logs are in the `zimaker-data` volume). To clear old job logs, use **Remove from list**, or delete `~/.zimaker/jobs`.

## Files

- **Windows:**
  - `Install ZIMaker.cmd` / `Uninstall ZIMaker.cmd`: the installer and uninstaller (scripts in `app/install.ps1` and `app/uninstall.ps1`).
  - `ZIMaker.vbs`: the launcher.
  - `Create desktop shortcut.cmd`: (re)creates the desktop icon.
  - `Start ZIMaker (with console).cmd`: the launcher with a visible console, for troubleshooting.
- **Linux:** `install.sh`, `uninstall.sh`, and `zimaker.sh` (the launcher).
- **Docker:** `docker-compose.nas.yml` (all a NAS needs), `docker-compose.yml` and `Dockerfile` (for your own computer), `.github/workflows/docker.yml` (builds and publishes the image), `docker-build.sh`, `docker-entrypoint.sh` and `docker-env.sh` (what both use), and `.dockerignore`.
- **All:**
  - `app/setup.py`: first-run setup.
  - `app/server.py`: the local web app.
  - `app/ui.html`: the page you see.
  - `app/viewer.html`: the ZIM viewer.
  - `app/share/`: peer-to-peer sharing. `share.js` runs with Node.js; `package.json` and `package-lock.json` pin the exact library versions it uses. Its state (your library's keys, what you share and follow, unfinished downloads) is in `~/.zimaker/share`; delete that folder to get a new link.
  - `app/icon.ico` and `app/icon.png`: the app icon.
  - `app/zc/`: the converter.
    - `ia.py`: archive.org.
    - `web.py`: websites.
    - `epub.py`, `pdf.py`, `formats.py`: files.
    - `media.py`: audio and video.
    - `library.py`: Project Gutenberg, Standard Ebooks, Wikisource, OpenStax, LibriVox and IIIF.
    - `emails.py`: EML and MBOX.
    - `tools.py`: finds the optional tools.
    - `settings.py`: settings and profiles.
    - `images.py`: picture detection.
    - `edit.py`: edited copies of a ZIM.
    - `share.py`: sets up and runs sharing (`app/share/share.js`).
    - `tor.py` and `onion.py`: sending, receiving and downloading over Tor (ZIMaker's own Tor, and the OnionShare-compatible pages it serves). Their state (Tor's data, the addresses' keys) is in `~/.zimaker/onion`.
    - `merge.py`: combining ZIMs into one.
    - `builder.py`: ZIM writing and validation.
    - `runner.py`: runs one job.
    - `update.py`: updates from GitHub.
    - `deps.py`: installs the libraries, Pandoc and zimcheck.
    - `common.py`: shared helpers (paths, downloads, proxy and network settings).
