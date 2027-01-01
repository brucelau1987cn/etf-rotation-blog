import gzip
import json

import pytest

from scripts import project_runtime


@pytest.mark.parametrize('previous_asset', [None, b'previous'])
def test_packaging_missing_source_fails_without_changing_assets(tmp_path, previous_asset):
    from scripts import recommendation_asset as asset

    dist = tmp_path / 'dist'
    packed = dist / 'data' / asset.PACKED_NAME
    if previous_asset is not None:
        packed.parent.mkdir(parents=True)
        packed.write_bytes(previous_asset)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}

    with pytest.raises(FileNotFoundError, match=asset.NAME):
        asset.package_recommendations(dist)

    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


def test_astro_build_packages_complete_recommendations_without_large_asset(tmp_path, monkeypatch):
    monkeypatch.setattr(project_runtime, 'ROOT', tmp_path)
    raw = (json.dumps({'date': '2026-12-30', 'watch': [{'note': '完整 空格\n历史'}],
                       'historical_evidence': {'old': [None, True, '中文' * 1000]}}, ensure_ascii=False) + '\n').encode()
    source = tmp_path / 'public/data/garden-recommendations.json'
    source.parent.mkdir(parents=True)
    source.write_bytes(raw)
    dist = tmp_path / 'dist/data'
    dist.mkdir(parents=True)

    def run(command, **kwargs):
        if command[:3] == ['npx', 'astro', 'build']:
            (dist / source.name).write_bytes(raw)
    monkeypatch.setattr(project_runtime, 'run', run)
    monkeypatch.setattr(project_runtime, 'asset_version', lambda env: 'fixture')
    project_runtime.astro_build()
    packed = dist / 'garden-recommendations.payload.gz'
    assert packed.is_file(), 'build must package full recommendation bytes'
    assert gzip.decompress(packed.read_bytes()) == raw
    assert not (dist / source.name).exists()
    assert source.read_bytes() == raw
    before = packed.read_bytes()
    project_runtime.astro_build()
    assert packed.read_bytes() == before


def test_legacy_deploy_restores_compressed_head_bytes(tmp_path, monkeypatch):
    import subprocess
    from scripts import pages_release
    relative = 'public/data/garden-recommendations.json'
    raw = b'{"historical_evidence":{"original":true}}\n'
    monkeypatch.setattr(pages_release, 'ROOT', tmp_path)
    monkeypatch.setattr(pages_release, 'EXTERNAL_DIRTY', {relative})
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=(relative + '\n').encode() if command[1] == 'ls-tree' else raw)
    monkeypatch.setattr(pages_release.subprocess, 'run', run)
    pages_release.restore_tracked_public_files()
    assert not (tmp_path / 'dist/data/garden-recommendations.json').exists()
    assert gzip.decompress((tmp_path / 'dist/data/garden-recommendations.payload.gz').read_bytes()) == raw


def test_packaging_rejects_oversize_without_replacing_previous_asset(tmp_path, monkeypatch):
    import pytest
    from scripts import recommendation_asset as asset
    target = tmp_path / 'data' / asset.NAME
    target.parent.mkdir()
    raw = b'{"history":"preserved"}'
    target.write_bytes(raw)
    packed = target.with_name(asset.PACKED_NAME)
    packed.write_bytes(b'previous')
    monkeypatch.setattr(asset, 'MAX_ASSET_BYTES', 1)
    with pytest.raises(ValueError, match='asset limit'):
        asset.package_recommendations(tmp_path)
    assert target.read_bytes() == raw
    assert packed.read_bytes() == b'previous'


def test_packaging_replace_failure_preserves_json_and_previous_asset(tmp_path, monkeypatch):
    import pytest
    from pathlib import Path
    from scripts import recommendation_asset as asset
    target = tmp_path / 'data' / asset.NAME
    target.parent.mkdir()
    target.write_bytes(b'{"history":null}')
    packed = target.with_name(asset.PACKED_NAME)
    packed.write_bytes(b'previous')
    monkeypatch.setattr(Path, 'replace', lambda *args: (_ for _ in ()).throw(OSError('injected')))
    with pytest.raises(OSError, match='injected'):
        asset.package_recommendations(tmp_path)
    assert target.read_bytes() == b'{"history":null}'
    assert packed.read_bytes() == b'previous'
    assert not list(target.parent.glob('*.tmp'))
