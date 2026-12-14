from pathlib import Path
from types import SimpleNamespace

from app.installer import clean_reinstall
from app.security import lta_archive
from app.workers import remote_desktop


def test_reinstall_rejects_nonregistered_setup(monkeypatch, tmp_path):
    monkeypatch.setattr(clean_reinstall, 'log_paths_for_install', lambda: {})
    monkeypatch.setattr(clean_reinstall, 'owned_paths_preview', lambda: {})
    monkeypatch.setattr(clean_reinstall, 'verify_confirm_token', lambda *_: None)
    monkeypatch.setattr(clean_reinstall, 'sys', SimpleNamespace(platform='win32'))
    result = clean_reinstall.start_clean_reinstall_detached(
        confirm_token='test', acknowledged_roots=[], final_confirm=True,
        setup_exe=str(tmp_path / 'JarvisSetup.exe'),
    )
    assert result['status'] == 'aborted'
    assert 'overrides are not allowed' in result['reason']


def test_rdp_launch_uses_windows_system_client(monkeypatch, tmp_path):
    def system_directory(buffer, _length):
        buffer.value = str(tmp_path)
        return len(buffer.value)

    calls = []
    def shell_execute(*args):
        calls.append(args)
        return 42

    monkeypatch.setattr(remote_desktop.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(remote_desktop.ctypes, 'windll', SimpleNamespace(
        kernel32=SimpleNamespace(GetSystemDirectoryW=system_directory),
        shell32=SimpleNamespace(ShellExecuteW=shell_execute),
    ), raising=False)
    result = remote_desktop.launch_rdp('node.example:3389')
    assert result['started']
    assert calls == [(None, 'open', str(tmp_path / 'mstsc.exe'), '/v:node.example:3389', None, 1)]


def test_lta_launch_uses_literal_archive_path(monkeypatch, tmp_path):
    name = '7z.exe' if lta_archive.sys.platform == 'win32' else '7z'
    binary = tmp_path / name
    binary.touch()
    archive = tmp_path / 'case sample.7z'
    dest = tmp_path / 'authorized output'
    monkeypatch.setenv('JARVIS_7Z_PATH', str(binary))
    monkeypatch.setattr(lta_archive, 'jobs_root', lambda: tmp_path)
    monkeypatch.setattr(lta_archive, 'data_dir', lambda: tmp_path)
    monkeypatch.setattr(lta_archive, 'assert_path_allowed', lambda path, **_: Path(path))
    calls = []
    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lta_archive.subprocess, 'run', run)
    assert lta_archive.extract_with_7z(archive, 'demo passphrase', dest) == []
    args, kwargs = calls[0]
    assert args[0][0] == kwargs['executable'] == str(binary)
    assert args[0][-2:] == ['--', str(archive)]
    assert kwargs['shell'] is False
