# Launcher APK

A small Android app that starts `launcher.py` inside Termux and shows it full screen.
Pages your apps open go to Chrome. The launcher itself still lives in Termux, so you can edit
`launcher.py` any time without rebuilding the APK.

## Get the APK

1. Create a new GitHub repository and upload everything in this folder (keep the `.github` folder).
2. Open the repository's **Actions** tab. The **Build APK** run starts by itself (or press **Run workflow**).
3. When it has a green tick, open the run and download **launcher-apk** at the bottom. Unzip it to get `app-debug.apk`.
4. Copy the APK to your phone and install it (allow "install unknown apps" if asked).

## One-time setup in Termux

Use Termux from F-Droid or GitHub (the old Play Store version doesn't support this).

```
cp launcher.py ~/launcher.py                      # launcher.py must be in Termux's home folder
mkdir -p ~/.termux
echo "allow-external-apps=true" >> ~/.termux/termux.properties
```

Then close Termux completely and open it again.

## Using it

Open **Launcher**. The first time, Android asks to allow running commands in Termux: allow it.
The app starts the launcher (if it isn't running) and shows it. Back leaves it running in Termux;
the launcher's own **Off** button shuts it down.

## If it says it can't start

- `launcher.py` is not in Termux's home folder (`~/launcher.py`).
- `allow-external-apps=true` is missing, or Termux wasn't restarted after adding it.
- Termux has no python: `pkg install python`.
- The permission was refused: Android settings > Apps > Launcher > Permissions.
