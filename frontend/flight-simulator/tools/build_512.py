"""Create a separate 512px GLB from the provided 1K asset.

Usage: python build_512.py source.glb destination.glb
The destination must not exist. Requires Pillow.
"""
import argparse
import io
import json
import struct
from pathlib import Path

from PIL import Image


def read_glb(path):
    with path.open("rb") as f:
        magic, version, length = struct.unpack("<4sII", f.read(12))
        if magic != b"glTF" or version != 2 or length != path.stat().st_size:
            raise ValueError("Expected a complete GLB 2.0 file")
        size, kind = struct.unpack("<II", f.read(8))
        if kind != 0x4E4F534A:
            raise ValueError("Missing JSON chunk")
        doc = json.loads(f.read(size))
        size, kind = struct.unpack("<II", f.read(8))
        if kind != 0x004E4942:
            raise ValueError("Missing binary chunk")
        binary = f.read(size)
        if f.read(1):
            raise ValueError("Unexpected additional GLB chunks")
    return doc, binary


def build(source, destination):
    if source.resolve() == destination.resolve():
        raise ValueError("Source and destination must differ")
    doc, binary = read_glb(source)
    if len(doc["buffers"]) != 1 or "uri" in doc["buffers"][0]:
        raise ValueError("Expected one embedded buffer")
    views = doc["bufferViews"]
    image_views = {}
    for image in doc.get("images", []):
        if "bufferView" not in image:
            raise ValueError("Expected embedded images")
        index = image["bufferView"]
        if index in image_views:
            raise ValueError("Shared image buffer view is unsupported")
        image_views[index] = image
    if any(a.get("bufferView") in image_views for a in doc.get("accessors", [])):
        raise ValueError("Image data overlaps an accessor")
    result = bytearray()
    for index, view in enumerate(views):
        if view["buffer"] != 0:
            raise ValueError("Unexpected buffer")
        offset = view.get("byteOffset", 0)
        data = binary[offset:offset + view["byteLength"]]
        if len(data) != view["byteLength"]:
            raise ValueError("Invalid buffer view")
        if index in image_views:
            mime = image_views[index].get("mimeType")
            with Image.open(io.BytesIO(data)) as image:
                if max(image.size) > 512:
                    image.thumbnail((512, 512), Image.Resampling.LANCZOS)
                    out = io.BytesIO()
                    if mime == "image/png":
                        image.save(out, format="PNG", compress_level=6)
                    elif mime == "image/jpeg":
                        image.save(out, format="JPEG", quality=92, subsampling=0)
                    else:
                        raise ValueError(f"Unsupported image type: {mime}")
                    data = out.getvalue()
        result.extend(b"\0" * (-len(result) % 4))
        view["byteOffset"] = len(result)
        view["byteLength"] = len(data)
        result.extend(data)
    doc["buffers"][0]["byteLength"] = len(result)
    result.extend(b"\0" * (-len(result) % 4))
    encoded = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    encoded += b" " * (-len(encoded) % 4)
    total = 12 + 8 + len(encoded) + 8 + len(result)
    with destination.open("xb") as f:
        f.write(struct.pack("<4sII", b"glTF", 2, total))
        f.write(struct.pack("<II", len(encoded), 0x4E4F534A))
        f.write(encoded)
        f.write(struct.pack("<II", len(result), 0x004E4942))
        f.write(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    build(args.source, args.destination)
