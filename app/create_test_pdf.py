import argparse
from pathlib import Path

DEFAULT_TARGET = Path(__file__).resolve().parent / "industrial_datasheet.pdf"
DEFAULT_TARGET_SIZE = 23 * 1024 * 1024


def build_test_pdf(target: Path, target_size: int = DEFAULT_TARGET_SIZE) -> None:
    """Create a padded 23 MB test PDF for upload testing."""
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        b"4 0 obj\n<< /Length 48 >>\nstream\nBT /F1 18 Tf 50 780 Td (Industrial Datasheet Test) Tj ET\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]

    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)

    xref_offset = len(pdf)
    pdf.extend(b"xref\n0 6\n")
    pdf.extend(b"0000000000 65535 f \n")

    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())

    pdf.extend(
        f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )

    if len(pdf) > target_size:
        raise ValueError("PDF is unexpectedly larger than target size")

    pdf.extend(b" " * (target_size - len(pdf)))
    target.write_bytes(pdf)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Generate a padded test PDF for datasheet uploads."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_TARGET,
        help="Where to write the PDF (default: next to this script).",
    )
    args = parser.parse_args()

    build_test_pdf(args.output)
    print(f"Created: {args.output}")
    print(f"Size: {args.output.stat().st_size:,} bytes")
