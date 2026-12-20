# Morse Station

A Morse code (CW) app for Windows and Linux, including Raspberry Pi 4/5: decode Morse from any audio input, and send typed
text either as an audio tone or by keying your radio directly in CW mode over a USB
serial line.

## Features

- **Decoder**: listens to any audio input (such as your radio's USB audio), finds the
  tone and follows the sender's speed automatically, with a level meter and squelch.
- **Two ways to send**
  - *Audio tone* through the sound card, with adjustable pitch, rise time and volume.
  - *Key radio*: switches the DTR or RTS line of a serial port, so the radio sends
    real CW in CW mode.
- **Farnsworth timing**: send letters at one speed with extra spacing between them.
- **Prosigns**: type `<AR>`, `<SK>`, `<BT>`, `<KN>` and so on to send them run together.
- **10 phrase buttons** (CQ, report, rig, weather, 73 …), all editable, with fill-in
  fields such as `{MYCALL}`, `{CALL}`, `{RST}`, `{NAME}`, `{QTH}`, `{RIG}` and `{WX}`.
- **Light, dark or match-system theme.**
- **Remembers your settings** (devices, port, speeds, phrases) between sessions.

## Download (Windows)

Get `MorseStation.exe` from the [Releases](../../releases) page and run it. There's
nothing to install.

**Windows may warn you the first time.** The exe isn't code-signed, so SmartScreen shows
"Windows protected your PC". Click **More info**, then **Run anyway**. Some antivirus
programs wrongly flag apps built with PyInstaller; you can build it yourself from
source instead (see below).

### Requirements

- Windows 10 or 11 (64-bit)
- To key a radio: your radio's USB driver. For Yaesu radios that's the CP210x
  virtual COM port driver from Yaesu's website.

## Linux and Raspberry Pi

Tested target: **Raspberry Pi 4 or 5 with 64-bit Raspberry Pi OS** (Bookworm or newer).
Other Debian/Ubuntu-based Linux systems work the same way.

1. Install the system packages:
   ```
   sudo apt install git python3-tk python3-venv libportaudio2 binutils
   ```
2. Get the code and build it:
   ```
   git clone https://github.com/aminakirby/MorseStation.git
   cd MorseStation
   bash build.sh
   ```
   This creates `dist/MorseStation`, a single program you can run directly. At the
   end, the script offers to add Morse Station to your desktop menu. The first build
   takes a few minutes on a Pi.
3. To key a radio, give your user access to serial ports, then log out and back in:
   ```
   sudo usermod -aG dialout $USER
   ```

Linux notes:
- **Radio ports** appear as `/dev/ttyUSB0`, `/dev/ttyUSB1` and so on. For Yaesu radios
  with two ports (such as the FT-991A), the app labels the keying port
  "Standard Com Port" and picks it automatically, as on Windows.
- **Audio devices**: the radio shows up as something like `USB Audio CODEC: - (hw:2,0)`.
  If a device won't open, choose `pulse`, `pipewire` or `default` instead; those
  route to the same hardware and accept any format.
- **No drivers needed**: Linux already includes the CP210x USB serial driver.

## ⚠ Safety: keying mode transmits

When **Send via** is set to **Key radio**, the app keys your transmitter. **Some radios
transmit even with break-in (BK-IN) turned off.** The FT-991A does when PC keying is
enabled. Before you send anything:

- connect an antenna or a **dummy load**;
- start at **low power**;
- transmit only on frequencies and modes your license allows.

You need an amateur radio license to transmit. Decoding and audio-tone mode don't
need one.

## Quick start

### Decoding

1. **Input**: choose your radio's audio device, for example
   `Microphone (USB Audio CODEC) (MME)`. If you plug the radio in after starting the
   app, click **Refresh**.
2. Click **Start listening**. Leave **Auto** on for Pitch and WPM.
3. If noise shows up as stray `E` and `I` characters, raise **Squelch**, typically to
   15–20 dB, so the red line on the meter sits above the noise. Narrowing your radio's
   CW filter helps too.

### Sending an audio tone

Set **Send via** to *Audio tone*, pick an **Output** device, type your text and press
**Play** (or Ctrl+Enter).

### Keying a radio (example: Yaesu FT-991A)

On the radio:
- Mode **CW**
- Menu **PC KEYING = DTR** (menu 060 on the FT-991A; check your manual)
- **BK-IN on**, set to **SEMI**. The CW BK-IN DELAY menu sets how long the radio stays in
  transmit between characters. Set it longer than your word gap (about 500 ms at
  20 WPM) to stay keyed through a whole message.

In the app:
- **Send via**: *Key radio (serial, CW mode)*
- **Port**: the radio's *Standard COM Port* (picked automatically when found)
- **Line**: *DTR*

Close any other program that uses the same COM port, such as a logger or a digital-mode
program. USB serial timing works well up to about 30 WPM.

Other radios work the same way: anything that can key CW from a serial DTR or RTS line.

## Phrases

Fill in your details once: **My call**, **My name**, **QTH**, **Rig**, **Power**,
**Antenna** and **WX**. Each contact's **Their call**, **Their name** and **RST** go in
their own fields. Click a phrase to put it in the transmit box with the fields filled
in. Tick **Send immediately** to send it straight away (it still shows in the box as
it's sent). Use **Edit phrases…** to rename, rewrite or reorder the 10 slots.

If a phrase uses a field you left blank, the app tells you instead of sending it.

## Settings

Settings are saved automatically:
- Windows: `%APPDATA%\MorseStation\settings.json`
- Linux: `~/.config/MorseStation/settings.json`

Delete that file to start over with the defaults.

## Build from source (Windows)

Linux builds are covered in [Linux and Raspberry Pi](#linux-and-raspberry-pi) above.

Requires Python 3 for Windows (with "Add python.exe to PATH" ticked).

- **Run directly**:
  ```
  pip install -r requirements.txt
  python morse_station.py
  ```
- **Build the exe**: double-click `build.bat`. It creates a clean environment in
  `build-env\` and writes `dist\MorseStation.exe`.

## License

[MIT](LICENSE)
