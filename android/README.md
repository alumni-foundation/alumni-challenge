# The Android app

A Trusted Web Activity: a small Android app that opens `https://appalumni.africa` full screen. It has
no screens of its own, so a web deploy updates the app too. This folder was generated with
Bubblewrap (`@bubblewrap/core` 1.28.0) from the web app's manifest.

| | |
|---|---|
| Package name | `foundation.alumnichallenge.app` (**permanent** once uploaded to Play) |
| Domain | `appalumni.africa` |
| Opens at | `/start` |
| Name / under the icon | Alumni Challenge / Alumni |
| Notifications | passed through from the web app |

## Before you start

1. The web app with the install and Android changes is **live** at `https://appalumni.africa`.
   `https://appalumni.africa/manifest.webmanifest` and `/.well-known/assetlinks.json` both open
   (the second shows `[]` for now).
2. On your computer: [Node.js](https://nodejs.org) 20 or newer, then

   ```sh
   npm install -g @bubblewrap/cli
   bubblewrap doctor
   ```

   The first run offers to download the Java kit (JDK 17) and the Android tools. Say yes. Allow a few
   GB of disk space.

Run every command below from this `android/` folder.

## 1. Create the upload key (once)

`keytool` comes with the JDK (Bubblewrap puts it under `~/.bubblewrap/jdk/`; use its `bin/keytool` if
the command is not found). Keep the key **outside this repository**:

The commands work in PowerShell and in a Mac or Linux terminal.

```sh
mkdir "$HOME/alumni-keys"
keytool -genkeypair -v -keystore "$HOME/alumni-keys/upload-key.keystore" -alias upload -keyalg RSA -keysize 2048 -validity 10000
```

Save the file and its passwords somewhere safe and backed up (a password manager). Never commit it
and never send it to anyone. If it is lost, Play support can reset an upload key, but it takes days.

Read its fingerprint and keep the `SHA256:` line:

```sh
keytool -list -v -keystore "$HOME/alumni-keys/upload-key.keystore" -alias upload
```

## 2. Build the app bundle (.aab)

```sh
bubblewrap build --signingKeyPath="$HOME/alumni-keys/upload-key.keystore" --signingKeyAlias=upload
```

It asks for the two passwords (or set `BUBBLEWRAP_KEYSTORE_PASSWORD` and `BUBBLEWRAP_KEY_PASSWORD`).
It writes `app-release-bundle.aab` (for Play) and `app-release-signed.apk` (for trying on a phone).
If it asks whether to update the project because `twa-manifest.json` changed, say yes.

If `git status` then shows the key path changed in `twa-manifest.json`, do not commit that change.

## 3. Set up Play Console and Play App Signing

1. Open a [Play Console](https://play.google.com/console) developer account (one-off fee; Google
   checks your identity, which can take days). Use the foundation's account type if it has one: check
   what Play currently asks of a new **personal** account before it may publish (such as a closed test
   with a number of testers for a number of days).
2. **Create app**: name "Alumni Challenge", language, App, Free.
3. **Test and release → Testing → Internal testing → Create new release**. When offered **Play App
   Signing**, keep it on (Google holds the key that signs what people install).
4. Upload `app-release-bundle.aab`, save and roll out. Add your own address as a tester.
5. Fill in the tasks on the app's dashboard: privacy policy address, app access (give reviewers a
   test account that works), data safety, content rating, target audience, store listing (the 512 px
   icon is `store_icon.png`; you also need a feature graphic and phone screenshots).

## 4. Tell the website about both keys

1. In Play Console open **App integrity → App signing** (under Test and release / Setup). Copy the
   **SHA-256 certificate fingerprint** of the **app signing key**, and of the **upload key**.
2. Set it on the **web** service in Coolify, both on one line with a comma, then redeploy or restart
   the web service:

   ```
   ANDROID_CERT_SHA256=<app signing SHA-256>,<upload SHA-256>
   ```

3. Check the site lists them: open `https://appalumni.africa/.well-known/assetlinks.json`. Then check
   Google can read it:

   ```
   https://digitalassetlinks.googleapis.com/v1/statements:list?source.web.site=https://appalumni.africa&relation=delegate_permission/common.handle_all_urls
   ```

   Both fingerprints should appear. If Cloudflare shows a challenge page there, add a rule that skips
   bot protection for `/.well-known/*`. It must answer directly, with no redirect.

## 5. Check there is no browser bar

1. On an Android phone, install from the internal testing link (this copy is signed by Play).
2. Open the app. **No address bar** should appear at the top: only the app, in its own window.
3. Sign in, open a conversation, and turn on **Settings → Notifications**. Send a message from another
   account with the app closed: a notification should arrive.

A bar still showing means Android could not match the app to the site: the fingerprint of the copy
you installed is missing from `assetlinks.json`, or the file was not readable when the app was
installed. Fix it, then uninstall and reinstall (Android remembers the result for a while). An APK you
built or installed yourself is signed with **your** key, not Play's, so it shows no bar only when that
key's fingerprint is listed too.

## Releasing a new version

Web changes need no new app. To change the app itself (name, icon, colours, newer Android target):
edit `twa-manifest.json`, run `bubblewrap update` (it raises `appVersionCode`), build as in step 2,
upload the new bundle, and commit the changed project files.
