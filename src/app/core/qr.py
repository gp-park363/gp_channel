"""로그인 화면에서 휴대폰으로 같은 주소를 열 수 있게 QR 코드를 그린다."""

import io
from ipaddress import ip_address

import segno
from markupsafe import Markup


def is_loopback(host: str) -> bool:
    """이 컴퓨터 안에서만 열리는 주소는 휴대폰에서 열 수 없다."""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def qr_svg(text: str) -> Markup:
    buffer = io.BytesIO()
    # 어두운 화면에서도 읽히도록 흰 바탕과 여백을 둔다.
    segno.make(text, error="m").save(
        buffer,
        kind="svg",
        xmldecl=False,
        omitsize=True,
        border=3,
        title="QR 코드",
        dark="#000",
        light="#fff",
    )
    return Markup(buffer.getvalue().decode())
