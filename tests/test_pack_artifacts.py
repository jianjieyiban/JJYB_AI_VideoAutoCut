import tarfile

from scripts.pack_artifacts import pack_targz


def test_linux_archive_restores_executable_modes_from_windows_source(tmp_path):
    source = tmp_path / 'onedir'
    binaries = [
        source / 'jjyb-ai-smartcut',
        source / '_internal' / 'ffmpeg' / 'ffmpeg',
        source / '_internal' / 'ffmpeg' / 'ffprobe',
    ]
    for binary in binaries:
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b'binary')
        binary.chmod(0o666)
    data = source / '_internal' / 'data.json'
    data.write_text('{}')
    archive = tmp_path / 'linux.tar.gz'

    pack_targz(source, archive)

    with tarfile.open(archive) as packed:
        for binary in binaries:
            member = packed.getmember(binary.relative_to(source).as_posix())
            assert member.mode & 0o111 == 0o111
        assert packed.getmember('_internal/data.json').mode & 0o111 == 0
