"""Shared Arch and Artix BIOS MBR partitioning functions."""

import fcntl
import json
import os
import re
import shlex
import struct
import subprocess
import zlib

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, RadioSet, RichLog, Static, TabbedContent

class BackupGPTConfirmation(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    CSS = """
    BackupGPTConfirmation { align: center middle; }
    #backup_gpt_dialog { width: 72; max-width: 100%; height: auto; padding: 1 2; background: $surface; }
    #backup_gpt_buttons { height: auto; margin-top: 1; }
    """

    def __init__(self, disk):
        super().__init__()
        self.disk = disk

    def compose(self) -> ComposeResult:
        disk = self.disk
        model = (disk.get("model") or "").strip() or "Unknown model"
        with Vertical(id="backup_gpt_dialog"):
            yield Static(
                f"{disk['path']}  |  {model}  |  {disk['size'] / 1024**3:.2f} GiB\n\n"
                f"Backup GPT signature (gpt) detected at {disk['backup_gpt_offset']:#x}. "
                "Erasing it and creating partitions can destroy recoverable data.",
                markup=False,
            )
            with Horizontal(id="backup_gpt_buttons"):
                yield Button("Cancel", id="cancel_backup_gpt")
                yield Button("Erase signature and continue", id="erase_backup_gpt", variant="error")

    def on_mount(self):
        self.query_one("#cancel_backup_gpt", Button).focus()

    def action_cancel(self):
        self.dismiss(False)

    @on(Button.Pressed)
    def confirm_backup_gpt(self, event: Button.Pressed):
        event.stop()
        self.dismiss(event.button.id == "erase_backup_gpt")

class SlArchInstaller(T2ArchInstaller):
    BLKRRPART = 0x125f
    BIOS_DISABLED_REASON = ""
    _empty_mbr = None
    _approval = None

    @on(events.Mount)
    async def mount_mbr_choices(self):
        if self.uefi:
            return
        keep = Button("Create Partitions (Keep MBR)", id="keep_mbr_btn")
        convert = Button("Create Partitions (Convert to GPT)", id="convert_mbr_btn")
        keep.display = convert.display = False
        await self.query_one("#partition_scroll").mount(keep, convert, after="#create_partitions_btn")

    def refresh_mbr_choices(self, probe=False):
        if self.uefi:
            return
        previous = self._empty_mbr
        self._empty_mbr = None
        selected = self.query_one("#disk_input", Input).value.strip()
        if probe and self.disk and selected and not self.post_install_mode:
            if os.path.realpath(selected) == os.path.realpath(self.disk):
                try:
                    self._empty_mbr = self.empty_mbr_state()
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                    pass
        visible = self._empty_mbr is not None
        self.query_one("#create_partitions_btn", Button).display = not visible
        self.query_one("#keep_mbr_btn", Button).display = visible
        self.query_one("#convert_mbr_btn", Button).display = visible
        if visible or previous:
            note = " (Keep MBR uses a 1 MiB gap instead of a BIOS partition)" if visible else ""
            self.query_one("#partition_info", Static).update(f"Disk: {self.disk}{note}")
        if visible and self._empty_mbr != previous:
            self.query_one("#console", RichLog).write(
                f"{self.disk} has an empty MBR (DOS) partition table. Choose whether to keep MBR "
                "or replace it with GPT. Either option creates and formats new partitions."
            )

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated):
        self.refresh_mbr_choices(probe=event.pane.id == "partition_tab")

    def on_input_changed(self, event: Input.Changed):
        if event.input.id == "disk_input":
            self.refresh_mbr_choices()

    @on(RadioSet.Changed)
    def refresh_partition_options(self, event: RadioSet.Changed):
        if event.radio_set.id in ("filesystem_choice", "bootloader_choice", "partition_mode"):
            self.refresh_mbr_choices(probe=self.query_one(TabbedContent).active == "partition_tab")

    @on(Button.Pressed, "#keep_mbr_btn, #convert_mbr_btn")
    async def choose_mbr_layout(self, event: Button.Pressed):
        if self.uefi or self._empty_mbr is None or self.query_one(TabbedContent).active != "partition_tab":
            return
        label = "dos" if event.button.id == "keep_mbr_btn" else "gpt"
        await self.create_approved_partitions(label, self._empty_mbr)

    async def create_approved_partitions(self, label, snapshot):
        self._approval = (label, snapshot)
        try:
            await self.create_partitions()
        finally:
            self._approval = None
            self.refresh_mbr_choices()

    def bios_create_target(self, *, allow_backup_gpt=False):
        if self.uefi or self.post_install_mode or self.bootloader_type not in ("grub", "limine"):
            raise ValueError("Choose GRUB or Limine in Start for BIOS partitioning.")
        disk = os.path.realpath(self.disk)
        selected = self.query_one("#disk_input", Input).value.strip()
        if not re.fullmatch(r"/dev/[\w.+-]+", disk) or os.path.realpath(selected) != disk:
            raise ValueError("Check the target whole disk in Start.")
        fields = "PATH,TYPE,RO,PTTYPE,PARTTYPE,PARTN,START,LOG-SEC,SIZE,FSTYPE,MOUNTPOINTS"
        data = subprocess.check_output(["lsblk", "--tree", "-bJp", "-o", fields, "--", disk], text=True)
        device, = json.loads(data)["blockdevices"]
        if device["path"] != disk or device["type"] not in ("disk", "loop") or device["ro"]:
            raise ValueError("Select a writable whole disk, not a partition or volume.")
        if not device.get("pttype") and not device.get("children"):
            self.check_disk_signatures(disk, device, allow_backup_gpt)
        if device.get("fstype") or any(device.get("mountpoints") or []):
            raise ValueError("The whole disk contains a filesystem or is in use.")
        self.disk = disk
        return device

    @staticmethod
    def check_disk_signatures(disk, device, allow_backup_gpt):
        columns = "TYPE,OFFSET" if allow_backup_gpt else "TYPE"
        signatures = subprocess.check_output(
            ["wipefs", "-n", "-i", "-O", columns, "--", disk], text=True
        )
        records = [line.split() for line in signatures.splitlines() if line.strip()]
        size, sector = device["size"], device["log-sec"]
        offset = size - sector
        if (allow_backup_gpt and not device.get("fstype") and sector >= 512
                and size > sector and size % sector == 0 and records == [["gpt", hex(offset)]]):
            device["backup_gpt_offset"] = offset
            device["model"] = subprocess.check_output(["lsblk", "-dno", "MODEL", "--", disk], text=True).strip()
        elif records:
            detected = ", ".join(record[0] for record in records)
            raise ValueError(f"Unrecognized whole-disk signature ({detected}). Inspect the disk before preparing it.")
        elif allow_backup_gpt and offset > 0:
            with os.fdopen(os.open(disk, os.O_RDONLY | os.O_NOFOLLOW), "rb") as target:
                magic = os.pread(target.fileno(), 8, offset)
            if len(magic) != 8 or magic == b"EFI PART":
                raise ValueError("Could not rule out an unverified backup GPT signature (gpt). Inspect the disk.")

    def bios_disk_identity(self, device):
        info = os.fstat(device.fileno())
        sysdev = f"/sys/dev/block/{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
        with open(f"{sysdev}/diskseq", encoding="ascii") as sequence:
            return (self.disk, info.st_ino, info.st_rdev, sequence.read().strip())

    def empty_mbr_state(self):
        layout = self.disk_layout()
        if layout.get("pttype") != "dos" or layout.get("children"):
            return None
        with os.fdopen(os.open(self.disk, os.O_RDONLY | os.O_EXCL), "rb", buffering=0) as device:
            layout = self.disk_layout()
            if (layout.get("pttype") != "dos" or layout.get("children") or layout.get("fstype")
                    or any(layout.get("mountpoints") or [])):
                return None
            signatures = subprocess.check_output(
                ["wipefs", "-n", "-i", "-O", "TYPE,OFFSET", "--", self.disk], text=True
            )
            sector = device.read(512)
            for offset in (layout["log-sec"], layout["size"] - layout["log-sec"]):
                magic = os.pread(device.fileno(), 8, offset)
                if len(magic) != 8:
                    return None
                if magic == b"EFI PART":
                    self.query_one("#console", RichLog).write(f"[ERROR] Found both MBR (dos) and GPT (gpt) signatures on {self.disk}.")
                    return None
            if signatures.split() != ["dos", "0x1fe"] or sector[446:] != bytes(64) + b"\x55\xaa":
                return None
            return (self.bios_disk_identity(device), layout["size"], layout["log-sec"], sector)

    def check_mbr_approval(self, approved):
        try:
            selected = self.query_one("#disk_input", Input).value.strip()
            if approved is not None and os.path.realpath(selected) == self.disk and self.empty_mbr_state() == approved:
                return True
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            pass
        self.query_one("#console", RichLog).write(
            "[ERROR] The target or its empty MBR changed or is in use. Check the disk and select the layout again."
        )
        return False

    @staticmethod
    def check_empty_backup_gpt(fd, header, sector_size, offset):
        (revision, header_size, header_crc, reserved, current, alternate, first, last, _,
         entries_lba, count, entry_size, entries_crc) = struct.unpack_from("<IIIIQQQQ16sQIII", header, 8)
        entry_bytes = count * entry_size
        entry_sectors = (entry_bytes + sector_size - 1) // sector_size
        if (revision != 0x00010000 or not 92 <= header_size <= sector_size or reserved
                or current != offset // sector_size or alternate != 1
                or entry_size < 128 or entry_size & (entry_size - 1)
                or not 16 * 1024 <= entry_bytes <= 1024**2
                or not 2 + entry_sectors <= first <= last < entries_lba
                or entries_lba + entry_sectors != current):
            raise ValueError("The backup GPT header or entry array layout could not be verified.")
        if zlib.crc32(header[:16] + bytes(4) + header[20:header_size]) != header_crc:
            raise ValueError("The backup GPT header checksum is invalid.")
        entries = os.pread(fd, entry_bytes, entries_lba * sector_size)
        if len(entries) != entry_bytes or zlib.crc32(entries) != entries_crc:
            raise ValueError("The backup GPT entry array could not be verified.")
        if entries != bytes(entry_bytes):
            raise ValueError("The backup GPT table contains partition entries or residual data.")

    def backup_gpt_snapshot(self, device):
        selected = self.query_one("#disk_input", Input).value.strip()
        if not selected or os.path.realpath(selected) != self.disk:
            raise ValueError("The target disk changed.")
        identity = self.bios_disk_identity(device)
        path_info = os.stat(self.disk, follow_symlinks=False)
        if (path_info.st_ino, path_info.st_rdev) != identity[1:3]:
            raise ValueError("The target disk changed.")
        disk = self.bios_create_target(allow_backup_gpt=True)
        offset = disk.get("backup_gpt_offset")
        number = identity[2]
        holders = f"/sys/dev/block/{os.major(number)}:{os.minor(number)}/holders"
        if offset is None or any(disk.get("mountpoints") or []) or os.listdir(holders):
            raise ValueError("The disk is in use or no longer has only a backup GPT signature.")
        sector_size = disk["log-sec"]
        fd = device.fileno()
        header = os.pread(fd, sector_size, offset)
        front = os.pread(fd, sector_size + 8, 0)
        if (len(header) != sector_size or len(front) != sector_size + 8
                or header[:8] != b"EFI PART" or front[sector_size:] == b"EFI PART"
                or front[510:512] == b"\x55\xaa"):
            raise ValueError("The backup GPT header could not be verified as the only header.")
        self.check_empty_backup_gpt(fd, header, sector_size, offset)
        return identity, disk, header

    def offer_backup_gpt_recovery(self):
        console = self.query_one("#console", RichLog)
        try:
            flags = os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(self.disk, flags), "rb") as device:
                fcntl.flock(device, fcntl.LOCK_EX | fcntl.LOCK_NB)
                approved = self.backup_gpt_snapshot(device)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            console.write(f"[ERROR] Cannot verify the backup GPT: {exc}")
            return

        options = (self.bootloader_type, self.partition_mode, self.filesystem_type, self.use_lvm)

        async def on_decision(confirmed):
            if not confirmed:
                console.write("Backup GPT recovery cancelled.")
            elif options != (self.bootloader_type, self.partition_mode, self.filesystem_type, self.use_lvm):
                console.write("[ERROR] Partitioning options changed. Check the disk and approve recovery again.")
            else:
                await self.create_approved_partitions("backup", approved)

        self.push_screen(BackupGPTConfirmation(approved[1]), on_decision)

    async def erase_backup_gpt(self, approved):
        console = self.query_one("#console", RichLog)
        identity, disk, header = approved
        offset = disk["backup_gpt_offset"]
        cleared = bytes(8) + header[8:]
        try:
            flags = os.O_RDWR | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(self.disk, flags), "r+b", buffering=0) as device:
                fcntl.flock(device, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if self.backup_gpt_snapshot(device) != approved:
                    raise ValueError("The selected disk or backup GPT header changed.")
                if os.pwrite(device.fileno(), cleared[:8], offset) != 8:
                    raise OSError("Could not erase the full backup GPT signature.")
                os.fsync(device.fileno())
                fcntl.ioctl(device.fileno(), self.BLKRRPART)
            if not await self.run_command("udevadm settle --timeout=10"):
                raise OSError("Could not verify the partition table reread.")
            flags = os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(self.disk, flags), "rb") as device:
                fcntl.flock(device, fcntl.LOCK_EX | fcntl.LOCK_NB)
                current = self.bios_create_target()
                if (self.bios_disk_identity(device) != identity or current["size"] != disk["size"]
                        or current["log-sec"] != disk["log-sec"] or current.get("pttype")
                        or current.get("children") or current.get("fstype")
                        or any(current.get("mountpoints") or [])
                        or os.pread(device.fileno(), len(cleared), offset) != cleared):
                    raise ValueError("The disk or the erased signature could not be verified.")
                self.check_empty_backup_gpt(device.fileno(), header, disk["log-sec"], offset)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            console.write(f"[ERROR] Cannot recover the backup GPT: {exc}")
            return False
        console.write(f"Cleared the backup GPT signature on {self.disk}.")
        return True

    async def create_bios_partitions(self):
        console = self.query_one("#console", RichLog)
        if self.query_one(TabbedContent).active != "partition_tab":
            return
        choice, snapshot = self._approval or (None, None)
        self._approval = None
        mbr_label = choice if choice in ("dos", "gpt") else None
        backup_gpt = snapshot if choice == "backup" else None
        if mbr_label and not self.check_mbr_approval(snapshot):
            return
        try:
            disk = self.bios_create_target(allow_backup_gpt=mbr_label is None)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            console.write(f"[ERROR] Cannot create: {exc}")
            return
        if backup_gpt is not None:
            if disk != backup_gpt[1]:
                console.write("[ERROR] The disk changed. Check the backup GPT and approve recovery again.")
                return
        elif "backup_gpt_offset" in disk:
            self.offer_backup_gpt_recovery()
            return
        elif mbr_label is None:
            if disk.get("pttype") == "dos":
                self.refresh_mbr_choices(probe=True)
                if self._empty_mbr is None:
                    console.write("[ERROR] Cannot create: Use Mount Existing for a prepared disk.")
                return
            await super().create_bios_partitions()
            return

        keep_mbr = mbr_label == "dos"
        sector = disk["log-sec"]
        if keep_mbr and disk["size"] // sector > 2**32:
            console.write("[ERROR] The disk exceeds the MBR address limit. Choose Convert to GPT.")
            return

        fat_boot = self.bootloader_type == "limine"
        include_swap = self.partition_mode == "partition_with_swap"
        planned = []
        if not keep_mbr:
            planned.append((1, self.BIOS_BOOT_GUID))
        if fat_boot:
            planned.append((1024, "0xc" if keep_mbr else "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"))
        if include_swap:
            planned.append((4096, "0x82" if keep_mbr else "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f"))
        if self.use_lvm:
            root_type = "0x8e" if keep_mbr else "e6d6d379-f507-44c2-a23c-238f2a3df928"
        else:
            root_type = "0x83" if keep_mbr else "0fc63daf-8483-4772-8e79-3d69d8477de4"
        planned.append((0, root_type))

        mib = 1024**2
        free_needed = sum(size for size, _ in planned) * mib + 128 * mib
        if disk["size"] < free_needed + 2 * mib:
            console.write("[ERROR] Insufficient usable space at the end of the disk for the selected layout.")
            return
        layout = "" if keep_mbr else "label: gpt\n"
        layout += f"start={mib // sector}, " + "".join(
            (f"size={size}MiB, " if size else "") + f"type={part_type}\n" for size, part_type in planned
        )
        flags = "--wipe never --wipe-partitions never"
        if keep_mbr:
            flags += " --append"
        lock = "--lock=nonblock" if backup_gpt else "--lock"
        command = f"sfdisk {lock} {flags} {shlex.quote(self.disk)} <<'EOF'\n{layout}EOF"
        if not await self.run_command(command.replace("sfdisk ", "sfdisk --no-act ", 1)):
            console.write("[ERROR] The selected partition layout failed validation.")
            return
        if mbr_label and not self.check_mbr_approval(snapshot):
            return
        if backup_gpt and not await self.erase_backup_gpt(backup_gpt):
            return
        if not await self.run_command(command):
            console.write("[ERROR] Partitioning failed.")
            return
        if not await self.run_command("udevadm settle"):
            return

        try:
            updated = self.bios_create_target()
            expected_identity = snapshot[0]
            with os.fdopen(os.open(self.disk, os.O_RDONLY | os.O_EXCL), "rb") as device:
                if self.bios_disk_identity(device) != expected_identity:
                    raise ValueError("The target disk changed after partitioning.")
            parts = sorted(updated.get("children") or [], key=lambda part: part["start"])
            if updated["pttype"] != (mbr_label or "gpt") or len(parts) != len(planned):
                raise ValueError("The new partition table does not match the approved layout.")
            position = mib
            for number, (part, (size, part_type)) in enumerate(zip(parts, planned), 1):
                if (part["type"] != "part" or part["partn"] != number
                        or (part["parttype"] or "").lower() != part_type
                        or part["start"] * 512 != position or (size and part["size"] != size * mib)
                        or part.get("fstype") or part.get("children") or any(part.get("mountpoints") or [])):
                    raise ValueError("A new partition does not match the approved layout.")
                position += part["size"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            console.write(f"[ERROR] Refusing to format: {exc}")
            return
        boot = parts[0 if keep_mbr else 1]["path"] if fat_boot else ""
        swap = parts[-2]["path"] if include_swap else ""
        await self.format_new_partitions(boot, swap, parts[-1]["path"])


if __name__ == "__main__":
    app = SlArchInstaller()
    app.run()
