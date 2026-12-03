# Setup & Installation

This was all configured and tested on a Raspberry Pi 5 (8GB RAM; 2GB is probably enough) running Debian 13 (trixie).

## Packages

The capture app requires MPV, FFmpeg, and PipeWire.

```sh
sudo apt install mpv ffmpeg pipewire pipewire-pulse wireplumber pulseaudio-utils python3-evdev nfs-common
```

## Config Changes

### Hardware

For setting up the Waveshare 3.5" DSI LCD:  
https://www.waveshare.com/wiki/3.5inch_DSI_LCD_(E)

For setting up the I2S amp/speaker:  
https://github.com/nulllaborg/i2s_audio_amplifier_module#raspberry-pi-application-examples

Since this only uses a single speaker (which defaults to the right channel for some reason), you need to configure PipeWire to mix stereo down to mono.
1. Copy [mono-speaker.conf](config/mono-speaker.conf) to `~/.config/pipewire/pipewire.conf.d/mono-speaker.conf`
2. Run `systemctl --user restart pipewire wireplumber`

### Kiosk mode

This makes it so `kiosk.sh` is run on boot for a more seamless UX.

1. Run `sudo raspi-config` > System Options > Boot > Console Autologin
2. Add the kiosk script to the end of `~/.profile` (example assumes it's at the home dir):

```sh
[ "$(tty)" = /dev/tty1 ] && [ -z "$DISPLAY" ] && ~/kiosk.sh
```

You can launch the desktop using Exit > Desktop within the app. To turn the kiosk off entirely remove the `~/.profile` line above from another TTY (i.e. ctrl+alt+f2).
