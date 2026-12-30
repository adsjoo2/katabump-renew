"""将 NODE_LINK 转换为 Xray 客户端配置；仅使用 Python 标准库。"""

import argparse
import base64
import binascii
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, unquote, urlsplit


class ConfigError(ValueError):
    """可直接展示给用户的配置错误，不包含节点凭据。"""


def decode_base64(value):
    try:
        return base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        ).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise ConfigError("节点的 Base64 数据无效") from None


def is_true(value):
    return str(value).lower() in ("1", "true")


def cert_fingerprint(value):
    value = value.strip()
    if not value:
        return ""
    # 兼容 openssl x509 -fingerprint -sha256 的整行输出。
    value = re.sub(r"^sha256\s+Fingerprint=", "", value, flags=re.I)
    if not re.fullmatch(r"[0-9a-fA-F]{64}|(?:[0-9a-fA-F]{2}:){31}[0-9a-fA-F]{2}", value):
        raise ConfigError("证书 SHA-256 指纹应为 64 位十六进制，可用冒号分隔")
    digest = value.replace(":", "").upper()
    return ":".join(digest[i:i + 2] for i in range(0, 64, 2))


def stream_settings(query, server, default_security, certificate):
    network = query.get("type", "tcp") or "tcp"
    network = {"splithttp": "xhttp", "raw": "tcp"}.get(network, network)
    if network not in ("tcp", "ws", "grpc", "xhttp", "httpupgrade"):
        raise ConfigError("当前转换器支持 tcp、ws、grpc、xhttp 和 httpupgrade 传输")
    stream = {"network": network}
    path = query.get("path") or "/"
    host = query.get("host", "")
    if network == "xhttp":
        mode = query.get("mode") or "auto"
        if mode not in ("auto", "packet-up", "stream-up", "stream-one"):
            raise ConfigError("xHTTP mode 无效")
        settings = {"path": path, "mode": mode}
        if host:
            settings["host"] = host
        if query.get("extra"):
            try:
                extra = json.loads(query["extra"])
            except (ValueError, TypeError):
                raise ConfigError("xHTTP extra 应为 URL 编码的 JSON 对象") from None
            if not isinstance(extra, dict):
                raise ConfigError("xHTTP extra 应为 JSON 对象")
            settings["extra"] = extra
        stream["xhttpSettings"] = settings
    elif network == "ws":
        stream["wsSettings"] = {"path": path}
        if host:
            stream["wsSettings"]["headers"] = {"Host": host}
    elif network == "httpupgrade":
        stream["httpupgradeSettings"] = {"path": path}
        if host:
            stream["httpupgradeSettings"]["host"] = host
    elif network == "grpc":
        stream["grpcSettings"] = {
            "serviceName": query.get("serviceName", path.lstrip("/")),
            "multiMode": query.get("mode") == "multi",
        }
        authority = query.get("authority") or host
        if authority:
            stream["grpcSettings"]["authority"] = authority

    security = query.get("security") or default_security
    if security not in ("none", "tls", "reality"):
        raise ConfigError("security 应为 none、tls 或 reality")
    stream["security"] = security
    sni = query.get("sni") or query.get("peer") or server
    fingerprint = query.get("fp") or "chrome"
    if security == "tls":
        tls = {"serverName": sni, "fingerprint": fingerprint}
        alpn = [item.strip() for item in query.get("alpn", "").split(",") if item.strip()]
        if alpn:
            tls["alpn"] = alpn
        pin = cert_fingerprint(
            certificate.strip() or query.get("pcs") or query.get("pinnedPeerCertSha256") or ""
        )
        if pin:
            tls["pinnedPeerCertSha256"] = pin
        elif is_true(query.get("allowInsecure")) or is_true(query.get("insecure")):
            raise ConfigError(
                "该节点要求跳过证书校验；请将 v2rayN 中可用的证书 SHA-256 指纹"
                "填入 GitHub Actions Secret NODE_CERT_SHA256"
            )
        stream["tlsSettings"] = tls
    elif security == "reality":
        if not query.get("pbk"):
            raise ConfigError("Reality 节点缺少 pbk 公钥参数")
        stream["realitySettings"] = {
            "serverName": sni,
            "fingerprint": fingerprint,
            "publicKey": query["pbk"],
            "shortId": query.get("sid", ""),
            "spiderX": query.get("spx", "/"),
        }
    return stream


def parse_vmess(content):
    try:
        node = json.loads(decode_base64(content))
    except ValueError:
        raise ConfigError("VMess 链接应包含 Base64 编码的 JSON 对象") from None
    if not isinstance(node, dict):
        raise ConfigError("VMess 链接应包含 JSON 对象")
    query = {
        key: str(node[source]) for key, source in {
            "type": "net", "path": "path", "host": "host", "sni": "sni",
            "fp": "fp", "alpn": "alpn", "security": "tls",
            "allowInsecure": "allowInsecure", "pcs": "pcs",
        }.items() if node.get(source) is not None
    }
    return node, query


def build_config(link, certificate=""):
    link = link.strip().split("#", 1)[0]
    if not link or any(char.isspace() for char in link):
        raise ConfigError("NODE_LINK 应为一条完整的节点分享链接")
    scheme, separator, content = link.partition("://")
    if not separator:
        raise ConfigError("NODE_LINK 缺少协议前缀")
    protocol = scheme.lower()
    protocol = {"socks5": "socks"}.get(protocol, protocol)
    if protocol not in ("vless", "vmess", "trojan", "socks"):
        raise ConfigError("当前 Xray 转换器支持 VLESS、VMess、Trojan 和 SOCKS5 链接")
    if protocol == "vmess":
        node, query = parse_vmess(content.split("#", 1)[0])
        server = node.get("add", "")
        port = node.get("port", 443)
        identity = node.get("id", "")
    else:
        try:
            uri = urlsplit(link)
            server, port = uri.hostname, uri.port
        except ValueError:
            raise ConfigError("节点地址或端口无效，IPv6 地址应放在方括号内") from None
        query = {key: values[0] for key, values in parse_qs(uri.query, keep_blank_values=True).items()}
        userinfo = uri.netloc.rsplit("@", 1)[0] if "@" in uri.netloc else ""
        identity = unquote(userinfo)
    if not isinstance(server, str) or not server:
        raise ConfigError("节点缺少服务器地址")
    try:
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        raise ConfigError("节点端口应为 1 至 65535 的整数") from None
    if protocol != "socks" and (not isinstance(identity, str) or not identity):
        raise ConfigError("节点缺少 UUID 或密码")

    # Xray 新版出站配置直接使用 settings，已移除 vnext / servers / users 嵌套。
    settings = {"address": server, "port": port}
    outbound = {"tag": "proxy", "protocol": protocol, "settings": settings}
    if protocol in ("vless", "vmess"):
        settings["id"] = identity
        if protocol == "vless":
            settings["encryption"] = query.get("encryption") or "none"
            if query.get("flow"):
                settings["flow"] = query["flow"]
        else:
            try:
                alter_id = int(node.get("aid") or 0)
            except (TypeError, ValueError):
                raise ConfigError("VMess aid 应为整数") from None
            if alter_id != 0:
                raise ConfigError("仅支持 aid=0 的 VMess AEAD 链接")
            settings["security"] = node.get("scy") or "auto"
    elif protocol == "trojan":
        settings["password"] = identity
    elif identity:
        if ":" not in identity:
            identity = decode_base64(identity)
        username, separator, password = identity.partition(":")
        if not separator or not username:
            raise ConfigError("SOCKS5 认证应为 user:password 或其 Base64 编码")
        settings.update({"user": username, "pass": password})
    if protocol != "socks":
        outbound["streamSettings"] = stream_settings(
            query, server, "tls" if protocol == "trojan" else "none", certificate
        )
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {"listen": "127.0.0.1", "port": 1080, "protocol": "socks",
             "settings": {"auth": "noauth", "udp": True}},
            {"listen": "127.0.0.1", "port": 1081, "protocol": "http", "settings": {}},
        ],
        "outbounds": [outbound],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".xray/config.json"))
    args = parser.parse_args()
    try:
        config = build_config(os.environ.get("NODE_LINK", ""), os.environ.get("NODE_CERT_SHA256", ""))
    except ConfigError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    outbound = config["outbounds"][0]
    network = outbound.get("streamSettings", {}).get("network", "tcp")
    print(f"[INFO] 已生成 Xray 配置 (协议={outbound['protocol']}, 传输={network})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
