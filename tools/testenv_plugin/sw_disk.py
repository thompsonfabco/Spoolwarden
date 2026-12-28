"""Where a test puts data too large for memory when testenv.sh named no folder; run as a script, prints that folder."""

DISK = "/var/tmp"  # on the disk, unlike a temp folder that may be a ramdisk

if __name__ == "__main__":
    print(DISK)
