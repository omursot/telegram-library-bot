"""Compact phrase-DF asset (v113 speed): exact df incl. 1-2,
definitive misses for common-token phrases, None (FTS fallback)
for phrases the asset cannot judge, stale-library rejection."""
import os
import sys
import tempfile
from array import array

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import phrasebuild, retrieval as R


def _build(tmp):
    tokens = sorted(["الله", "امام", "نماز", "شب", "روز"])
    tid = {t: i for i, t in enumerate(tokens)}
    occ = array("Q")
    # نماز شب df=2, امام زمان-like pair نماز روز df=1,
    # trigram نماز شب روز df=1, الله امام df=7
    occ.extend([(tid["نماز"] << 16) | tid["شب"]] * 2)
    occ.extend([(tid["نماز"] << 16) | tid["روز"]])
    occ.extend([(1 << 63) | (tid["نماز"] << 32)
                | (tid["شب"] << 16) | tid["روز"]])
    occ.extend([(tid["الله"] << 16) | tid["امام"]] * 7)
    occ_path = os.path.join(tmp, "occ.bin")
    with open(occ_path, "wb") as fh:
        occ.tofile(fh)
    out = os.path.join(tmp, "phrase_hash.bin")
    phrasebuild._write_asset(tokens, occ_path, out, chunk_total=0)
    return out


def _load(path):
    os.environ["PHRASE_HASH_PATH"] = path
    R._phrase_asset = None
    R._phrase_asset_sig = None
    R._phrase_asset_checked = 0.0
    return R._load_phrase_asset()


def test_phrase_asset_exact_and_definitive():
    with tempfile.TemporaryDirectory() as tmp:
        asset = _load(_build(tmp))
        assert asset is not None
        assert R._asset_phrase_df(asset, "نماز شب") == 2
        assert R._asset_phrase_df(asset, "نماز روز") == 1
        assert R._asset_phrase_df(asset, "الله امام") == 7
        assert R._asset_phrase_df(asset, "نماز شب روز") == 1
        # common-token phrase that never occurs: definitive 0,
        # never an FTS fallback scan
        assert R._asset_phrase_df(asset, "شب نماز") == 0
        assert R._asset_phrase_df(asset, "روز شب نماز") == 0
        # rare/unknown token: asset cannot judge
        assert R._asset_phrase_df(asset, "نماز بیتکوین") is None
        assert R._asset_phrase_df(asset, "نماز") is None
        many = R.phrase_df_many(["نماز شب", "شب نماز", "الله امام"])
        assert many == {"نماز شب": 2, "شب نماز": 0, "الله امام": 7}
        assert R.phrase_df_lookup("نماز روز") == 1


def test_phrase_asset_stale_library_ignored():
    with tempfile.TemporaryDirectory() as tmp:
        tokens = sorted(["الله", "امام"])
        occ_path = os.path.join(tmp, "occ.bin")
        with open(occ_path, "wb") as fh:
            array("Q", [(0 << 16) | 1]).tofile(fh)
        out = os.path.join(tmp, "phrase_hash.bin")
        # header claims a library size the running library is not
        phrasebuild._write_asset(tokens, occ_path, out,
                                 chunk_total=999999999)
        assert _load(out) is None


if __name__ == "__main__":
    test_phrase_asset_exact_and_definitive()
    test_phrase_asset_stale_library_ignored()
    print("PHRASE ASSET TESTS PASSED")
