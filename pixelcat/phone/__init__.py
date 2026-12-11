"""Pixel Cat on the phone: the phone app (Pixel Cat Mobile) shows this PC's chat and works in it.

The PC is the server: TLS with a self-signed certificate the phone pinned when it was paired (the
pairing code it scanned holds the certificate's SHA-256), on the same Wi-Fi only.  Everything the
phone does goes through the chat's own handlers and the same confirmation cards - a tap on the phone
counts like a click on the PC, nothing more.  Secrets never leave the PC; the cat's settings can only
be changed on the PC.
"""
