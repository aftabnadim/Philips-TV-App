#!/bin/bash
# Double-click to start the Philips TV Remote bridge. Keep this window open while using the remote.
cd "$(dirname "$0")"
exec /usr/bin/python3 philips_remote.py
