from nexusai.hardware.discovery import discover_storage, hardware_snapshot


def test_snapshot_shape_and_nullable_gpu(monkeypatch):
    monkeypatch.setattr(
        "nexusai.hardware.discovery.discover_gpus",
        lambda: [{"status": "not_implemented", "reason": "mock"}],
    )
    data = hardware_snapshot()
    assert data["cpu"]["logical_cores"] > 0
    assert data["memory"]["available_bytes"] > 0
    assert data["gpus"][0]["status"] == "not_implemented"
    assert data["gpus"][0].get("memory_total_bytes") is None
    assert isinstance(data["storage"], list)
    assert data["cpu"]["supported_instructions"] is None or isinstance(
        data["cpu"]["supported_instructions"], list
    )


def test_storage_excludes_virtual_filesystems_and_deduplicates_capacity(monkeypatch):
    class Partition:
        def __init__(self, device, mountpoint, fstype):
            self.device = device
            self.mountpoint = mountpoint
            self.fstype = fstype
            self.opts = "rw"

    partitions = [
        Partition("/dev/nvme0n1p1", "/", "ext4"),
        Partition("/dev/nvme0n1p1", "/mnt/bind", "ext4"),
        Partition("/dev/loop1", "/snap/app", "squashfs"),
        Partition("tmpfs", "/run", "tmpfs"),
        Partition("server:/share", "/mnt/share", "nfs4"),
    ]
    monkeypatch.setattr("nexusai.hardware.discovery.psutil.disk_partitions", lambda all=False: partitions)
    monkeypatch.setattr(
        "nexusai.hardware.discovery.psutil.disk_usage",
        lambda _mount: type("Usage", (), {"total": 100, "used": 40, "free": 60})(),
    )
    monkeypatch.setattr("nexusai.hardware.discovery.os.access", lambda *_: True)
    result = discover_storage()
    assert [item["mountpoint"] for item in result] == ["/", "/mnt/share"]
