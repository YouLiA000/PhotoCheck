"""Read-only presence summaries. Raw tag names and values stay in the ingest scope."""

from __future__ import annotations

from typing import Iterable

# Risk levels come only from existing v4 metadata rules. Additional source
# channels are informational, never detections or selectable decisions.
_CATEGORIES = {
    "gps": ("位置坐标", 3),
    "thumbnail": ("内嵌缩略图", 3),
    "datetime": ("拍摄时间", 2),
    "serial": ("设备序列号", 2),
    "device": ("设备或镜头", 1),
    "software": ("处理软件", 1),
    "author": ("作者或版权", None),
    "comment": ("图片备注", None),
    "xmp_person": ("XMP 人物标注", None),
    "xmp": ("XMP 附加信息", None),
    "iptc": ("IPTC 信息", None),
    "png": ("PNG 附加信息", None),
    "credentials": ("内容凭据标记", None),
}


def categories(ingested) -> tuple[str, ...]:
    from photocheck.core import metadata_residual_tags

    found = {d["subtype"] for d in ingested.detections if d["kind"] == "meta"}
    for tag in metadata_residual_tags(ingested.get_raw_metadata()):
        group, _, name = tag.partition(":")
        if group == "PNG":
            # PNG text keywords can be supplied by the author, including
            # private text. Never use the keyword as a label.
            found.add("png")
        elif group.startswith("XMP"):
            if name in {"RegionName", "PersonInImage", "RegionPersonDisplayName", "RegionPersonEmailDigest"}:
                found.add("xmp_person")
            else:
                found.add("xmp")
        elif group == "IPTC":
            found.add("iptc")
        elif group.startswith("C2PA") or name.startswith("C2PA"):
            found.add("credentials")
        elif name in {"Artist", "XPAuthor", "Copyright", "OwnerName", "CameraOwnerName"}:
            found.add("author")
        elif name in {"Comment", "UserComment", "XPComment", "ImageDescription"}:
            found.add("comment")
    return tuple(key for key in _CATEGORIES if key in found)


def describe(keys: Iterable[str]) -> list[dict]:
    return [
        {"id": key, "label": label, "risk": risk}
        for key, (label, risk) in _CATEGORIES.items() if key in keys
    ]


def comparison(keys: tuple[str, ...] | None, verified: bool) -> dict:
    """None means unavailable. Empty lists mean a check ran and found no items."""
    return {
        "source": describe(keys) if keys is not None else None,
        "output": [] if verified else None,
        "status": "verified" if verified else "unverified",
    }


def text_lines(summary: dict) -> list[str]:
    verified = summary.get("status") == "verified"
    lines = ["元数据对照", "-" * 40]
    source = summary.get("source")
    if source is None:
        lines.append("  原图检查记录缺失")
    elif not source:
        lines.append("  原图未检出所列元数据类别")
    else:
        for row in source:
            risk = f"（风险 {row['risk']}）" if row["risk"] else ""
            result = "未检出" if verified else "未核验"
            lines.append(f"  {row['label']}{risk}  原图检出 → 副本{result}")
    lines.append("  副本经 ExifTool 回读，未检出技术白名单之外的元数据" if verified
                 else "  副本元数据未完成核验，请重新生成")
    return lines
