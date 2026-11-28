#!/bin/sh
# postupgrade.sh - Vitoconnect Plugin

ARGV0=$0
ARGV1=$1 # temp folder
ARGV2=$2 # Plugin short name (NAME)
ARGV3=$3 # Plugin installation folder (FOLDER)
ARGV4=$4 # Plugin version
ARGV5=$5 # Base folder of LoxBerry

if [ -f /etc/environment ]; then
    . /etc/environment
fi

LBHOMEDIR=${LBHOMEDIR:-$ARGV5}
PDIR=$ARGV3
PDATA=${LBPDATA}/$PDIR
PBIN=${LBPBIN}/$PDIR
PDAEMON=${LBPDAEMON}/$PDIR

echo "<INFO> Vitoconnect postupgrade: Version $ARGV4"

# Restore config if backup exists
if [ -d "/tmp/${ARGV1}_upgrade/config/$PDIR" ]; then
    echo "<INFO> Stelle Konfiguration wieder her..."
    cp -v -r /tmp/${ARGV1}_upgrade/config/$PDIR/* $LBHOMEDIR/config/plugins/$PDIR/ 2>/dev/null
fi

# Restore persistent plugin data (token, quota) if missing in target
if [ -d "/tmp/${ARGV1}_upgrade/data" ]; then
    echo "<INFO> Stelle persistente Plugin-Daten (Token, Quota) wieder her..."
    mkdir -p "$PDATA"
    [ -f "/tmp/${ARGV1}_upgrade/data/token.save" ] && [ ! -f "$PDATA/token.save" ] && cp -v "/tmp/${ARGV1}_upgrade/data/token.save" "$PDATA/"
    [ -f "/tmp/${ARGV1}_upgrade/data/quota.json" ] && [ ! -f "$PDATA/quota.json" ] && cp -v "/tmp/${ARGV1}_upgrade/data/quota.json" "$PDATA/"
fi

# Remove old legacy cron jobs from v1.x (Vitoconnect now runs as daemon)
echo "<INFO> Bereinige alte Cronjobs aus Version 1.x..."
rm -f $LBHOMEDIR/system/cron/cron.*min/Vitoconnect 2>/dev/null
rm -f $LBHOMEDIR/system/cron/cron.hourly/Vitoconnect 2>/dev/null

# Ensure Python venv and permissions
VENV_DIR="$PDATA/venv"
if [ ! -d "$VENV_DIR" ]; then
    echo "<INFO> Erstelle Python Virtual Environment..."
    python3 -m venv "$VENV_DIR"
fi

if [ -f "$VENV_DIR/bin/pip" ]; then
    echo "<INFO> Aktualisiere PyViCare und paho-mqtt im venv..."
    "$VENV_DIR/bin/pip" install --upgrade PyViCare paho-mqtt
fi

if [ -d "$PBIN" ]; then
    chmod +x "$PBIN"/* 2>/dev/null
fi
if [ -d "$PDAEMON" ]; then
    chmod +x "$PDAEMON"/* 2>/dev/null
fi

# Restart daemon if running or installed
if [ -x "$PDAEMON/daemon.sh" ]; then
    echo "<INFO> Starte Vitoconnect Daemon neu..."
    "$PDAEMON/daemon.sh" restart 2>&1
fi

# Clean up temp folder
rm -rf /tmp/${ARGV1}_upgrade 2>/dev/null

echo "<OK> Vitoconnect Upgrade abgeschlossen."
exit 0
