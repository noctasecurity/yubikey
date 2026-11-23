"""Várias chaves virtuais num diretório: cada chave é um arquivo `<serial>.json`.

    ~/.local/share/yksim/39072602.json
    ~/.local/share/yksim/48120577.json

Só uma chave fica "plugada" por vez (há um único leitor vpcd). A chave usada por último é a de arquivo
modificado mais recentemente: abrir uma chave regrava o arquivo, então não há arquivo de índice.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Callable

from .card import VirtualYubiKey
from .state import SERIAL_MAX, SERIAL_MIN, DeviceState, random_serial

log = logging.getLogger("yksim.keys")

DEFAULT_DIR = os.path.expanduser("~/.local/share/yksim")
LEGACY_FILE = "state.json"  # formato antigo: uma chave só
_KEY_FILE = re.compile(r"^(\d+)\.json$")


def serial_arg(text: str) -> int:
    """Tipo para argparse: serial com exatamente 8 dígitos."""
    if not re.fullmatch(r"\d{8}", text) or not SERIAL_MIN <= int(text) <= SERIAL_MAX:
        import argparse

        raise argparse.ArgumentTypeError("o serial deve ter exatamente 8 dígitos (10000000–99999999)")
    return int(text)


class KeyStore:
    def __init__(self, directory: str = DEFAULT_DIR):
        self.dir = directory
        self._migrate_legacy()

    def path(self, serial: int) -> str:
        return os.path.join(self.dir, f"{serial}.json")

    def serials(self) -> list[int]:
        try:
            names = os.listdir(self.dir)
        except FileNotFoundError:
            return []
        return sorted(int(m.group(1)) for n in names if (m := _KEY_FILE.match(n)))

    def exists(self, serial: int) -> bool:
        return os.path.exists(self.path(serial))

    def last_used(self) -> int | None:
        serials = self.serials()
        return max(serials, key=lambda s: os.path.getmtime(self.path(s))) if serials else None

    def load(self, serial: int) -> DeviceState:
        return DeviceState.load(self.path(serial))

    def create(self, serial: int | None = None) -> int:
        """Cria uma chave nova (serial aleatório de 8 dígitos, se não for dado) e devolve o serial."""
        if serial is None:
            serial = random_serial(exclude=set(self.serials()))
        elif self.exists(serial):
            raise FileExistsError(f"já existe uma chave com o serial {serial}")
        state = DeviceState(serial=serial)
        VirtualYubiKey(state, self.path(serial))  # gera a CA de teste e a atestação F9, e grava
        state.save(self.path(serial))
        log.info("Chave nova criada: %d", serial)
        return serial

    def open(self, serial: int, touch: Callable[[int], bool] | None = None) -> VirtualYubiKey:
        """Abre uma chave existente e a marca como a usada por último."""
        path = self.path(serial)
        state = DeviceState.load(path)
        card = VirtualYubiKey(state, path, touch)
        state.save(path)
        return card

    def open_default(self, serial: int | None = None, touch: Callable[[int], bool] | None = None) -> VirtualYubiKey:
        """Abre `serial` (criando-a se não existir) ou, sem serial, a última usada (ou uma nova)."""
        if serial is None:
            serial = self.last_used()
        if serial is None or not self.exists(serial):
            serial = self.create(serial)
        return self.open(serial, touch)

    def _migrate_legacy(self) -> None:
        """Renomeia o antigo `state.json` para `<serial>.json`."""
        old = os.path.join(self.dir, LEGACY_FILE)
        if not os.path.exists(old):
            return
        try:
            serial = DeviceState.load(old).serial
        except Exception:
            log.exception("Não consegui ler %s; deixando como está", old)
            return
        new = self.path(serial)
        if os.path.exists(new):
            log.warning("%s não migrado: %s já existe", old, new)
            return
        os.replace(old, new)
        log.info("Estado antigo migrado: %s -> %s", old, new)


# ---- cópia para guardar fora do computador (exportar / importar) ------------------------------------------
# A chave do simulador é só um arquivo; a cópia é o mesmo estado (PIN, slots, certificados, CA de teste), cifrado
# com uma senha: scrypt (n=2**17, r=8, p=1) deriva a chave de 256 bits e AES-256-GCM cifra o JSON. O serial e o
# formato vão em claro e entram como dados associados (trocar o serial estraga a cópia). Sem a senha, a cópia não
# serve para nada. Continua sendo uma chave de LABORATÓRIO: nunca a ponha numa lista de confiança de produção.
EXPORT_FORMAT = "yksim-export-1"
_SCRYPT = {"n": 2**17, "r": 8, "p": 1}


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(password.encode("utf-8"))


def _aad(serial: int) -> bytes:
    return f"{EXPORT_FORMAT}:{serial}".encode()


def export_key(store: "KeyStore", serial: int, out: str, password: str) -> None:
    """Grava em `out` a cópia cifrada da chave `serial` (0600; nunca sobrescreve)."""
    import base64
    import json

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not store.exists(serial):
        raise FileNotFoundError(f"não há chave com o serial {serial} em {store.dir}")
    if len(password) < 12:
        raise ValueError("a senha da cópia precisa de pelo menos 12 caracteres")
    with open(store.path(serial), "rb") as f:
        plain = f.read()
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _derive(password, salt, **_SCRYPT)
    ct = AESGCM(key).encrypt(nonce, plain, _aad(serial))
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    doc = {"format": EXPORT_FORMAT, "serial": serial, "kdf": {"name": "scrypt", **_SCRYPT, "salt": b64(salt)},
           "cipher": "AES-256-GCM", "nonce": b64(nonce), "data": b64(ct)}
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # O_EXCL: never overwrite a file
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=1)
    log.info("Cópia cifrada da chave %d gravada em %s", serial, out)


def import_key(store: "KeyStore", src: str, password: str, replace: bool = False) -> int:
    """Lê a cópia cifrada `src`, confere e grava a chave no diretório; devolve o serial."""
    import base64
    import json

    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    with open(src) as f:
        doc = json.load(f)
    if doc.get("format") != EXPORT_FORMAT or doc.get("cipher") != "AES-256-GCM":
        raise ValueError(f"{src} não é uma cópia do yksim ({EXPORT_FORMAT})")
    serial = int(doc["serial"])
    if not SERIAL_MIN <= serial <= SERIAL_MAX:
        raise ValueError("serial fora da faixa de 8 dígitos")
    kdf = doc["kdf"]
    if kdf.get("name") != "scrypt" or not (2**14 <= int(kdf["n"]) <= 2**20) or int(kdf["r"]) > 16 or int(kdf["p"]) > 4:
        raise ValueError("parâmetros de derivação inesperados")
    key = _derive(password, base64.b64decode(kdf["salt"]), int(kdf["n"]), int(kdf["r"]), int(kdf["p"]))
    try:
        plain = AESGCM(key).decrypt(base64.b64decode(doc["nonce"]), base64.b64decode(doc["data"]), _aad(serial))
    except InvalidTag:
        raise ValueError("senha errada ou cópia alterada") from None
    state = json.loads(plain)
    if int(state.get("serial", -1)) != serial:
        raise ValueError("a cópia está inconsistente (serial)")
    if store.exists(serial) and not replace:
        raise FileExistsError(f"já existe a chave {serial} neste computador (use --replace para trocar)")
    os.makedirs(store.dir, mode=0o700, exist_ok=True)
    fd, tmp = __import__("tempfile").mkstemp(dir=store.dir, prefix=".yksim-")
    with os.fdopen(fd, "wb") as f:
        f.write(plain)
    os.chmod(tmp, 0o600)
    DeviceState.load(tmp)               # it must load as a key before it takes the place of one
    os.replace(tmp, store.path(serial))
    log.info("Chave %d importada de %s", serial, src)
    return serial
