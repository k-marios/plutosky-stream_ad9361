plutosky-stream for AD9361: SD card for the PlutoSky R1 (XC7Z020, AD9361)

BEFORE THE FIRST START
Fit a dummy load or an attenuator to both transmit ports (TX1, TX2). The board
sends a test tone there at every start, and its amplifiers are always on.

PUT IT ON A CARD
1. Format a microSD card as FAT32. The board does not start from exFAT, which
   many systems choose for cards larger than 32 GB.
2. Copy the files of this folder to the top level of the card, not the folder
   itself. To check them first, run "sha256sum -c SHA256SUMS" here.
3. Eject the card. With the board switched off, insert it and set the boot
   switch to SD card. Connect Ethernet and switch the board on.

CONNECT
The board has the address 192.168.200.10. Give the computer's Ethernet port
an address in the same network, such as 192.168.200.2 with the netmask
255.255.255.0.
Log in with "ssh root@192.168.200.10" and the password "analog". Anyone who
reaches the board can control its transmitter, so keep it on a network that
you trust.

Programs use the board through the SoapySDR module, which is built from the
source code. docs/install-sd.md there has more about the first start and what
to do when the board does not answer. LICENSES.txt has the licences. Keep it
with the files if you pass them on.
