#!/usr/bin/env bash
echo "Stopping DDipe Server..."
systemctl --user stop ddipe-server 2>/dev/null || pkill -f "/home/dubun/ddipe-webapp/server.py" 2>/dev/null
echo "DDipe stopped."
