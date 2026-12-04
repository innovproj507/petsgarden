# agent/providers/meta.py — Adaptador para Meta WhatsApp Cloud API
# Generado por AgentKit

"""
Conexion directa contra la API oficial de Meta.
Documentacion: https://developers.facebook.com/docs/whatsapp/cloud-api
"""

import hashlib
import hmac
import logging
import os

import httpx
from fastapi import Request

from agent.providers.base import MensajeEntrante, ProveedorWhatsApp

logger = logging.getLogger("agentkit")


class ProveedorMeta(ProveedorWhatsApp):
    """Proveedor de WhatsApp usando la API oficial de Meta (Cloud API)."""

    def __init__(self):
        self.access_token = os.getenv("META_ACCESS_TOKEN", "")
        self.phone_number_id = os.getenv("META_PHONE_NUMBER_ID", "")
        # Mismo cuidado que en zernio.py: una variable declarada pero vacia en el .env
        # devuelve "" y no el default, asi que se usa "or".
        # En produccion el token de verificacion y el secreto son obligatorios: sin ellos
        # el webhook quedaria abierto (o verificable con un valor adivinable).
        self.es_produccion = os.getenv("ENVIRONMENT", "development") == "production"
        self.verify_token = os.getenv("META_VERIFY_TOKEN") or (
            "" if self.es_produccion else "agentkit-verify"
        )
        self.app_secret = os.getenv("META_APP_SECRET", "")
        self.api_version = os.getenv("META_API_VERSION") or "v25.0"

        if not self.access_token or not self.phone_number_id:
            logger.warning(
                "Faltan META_ACCESS_TOKEN o META_PHONE_NUMBER_ID: el agente no va a poder responder"
            )
        if not self.app_secret:
            if self.es_produccion:
                logger.error(
                    "META_APP_SECRET no esta configurado en produccion: se RECHAZAN todos "
                    "los webhooks hasta que se configure."
                )
            else:
                logger.warning(
                    "META_APP_SECRET no esta configurado: los webhooks NO se verifican. "
                    "Sirve para probar, pero no lo dejes asi en produccion."
                )
        if not self.verify_token:
            logger.error("META_VERIFY_TOKEN no esta configurado en produccion: Meta no podra verificar el webhook")

    # ── Recibir ──────────────────────────────────────────────────────────

    async def validar_webhook(self, request: Request) -> str | None:
        """
        Meta hace un GET con hub.challenge la primera vez, para comprobar que la URL es tuya.
        Hay que devolver el challenge tal cual, como texto plano.
        """
        params = request.query_params
        if (
            self.verify_token
            and params.get("hub.mode") == "subscribe"
            and hmac.compare_digest(
                str(params.get("hub.verify_token", "")).encode("utf-8"),
                self.verify_token.encode("utf-8"),
            )
        ):
            return params.get("hub.challenge") or ""
        return None

    async def verificar_firma(self, request: Request) -> bool:
        """Compara el header X-Hub-Signature-256 contra el HMAC-SHA256 del cuerpo crudo."""
        if not self.app_secret:
            if self.es_produccion:
                logger.warning("Webhook rechazado: falta META_APP_SECRET en produccion")
                return False
            return True  # modo pruebas, ya se advirtio al arrancar

        cabecera = request.headers.get("X-Hub-Signature-256", "")
        if not cabecera.startswith("sha256="):
            logger.warning("Llego un webhook sin firma X-Hub-Signature-256: rechazado")
            return False

        cuerpo = await request.body()
        firma_esperada = hmac.new(
            self.app_secret.encode("utf-8"), cuerpo, hashlib.sha256
        ).hexdigest()

        # Igual que en zernio.py: compare_digest sobre str exige ASCII puro y un header
        # con bytes raros tiraria TypeError, devolviendo 500 en vez de 401.
        try:
            iguales = hmac.compare_digest(firma_esperada, cabecera.removeprefix("sha256="))
        except TypeError:
            logger.warning("La firma del webhook trae caracteres invalidos: rechazado")
            return False

        if not iguales:
            logger.warning("Firma de webhook invalida: rechazado")
            return False
        return True

    async def parsear_webhook(self, request: Request) -> list[MensajeEntrante]:
        """Recorre el payload anidado de Meta Cloud API."""
        body = await request.json()
        mensajes: list[MensajeEntrante] = []

        for entry in body.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value") or {}
                for msg in value.get("messages", []):
                    if msg.get("type") != "text":
                        # Audio, foto, ubicacion, etc.: no se procesan, pero main.py le
                        # avisa al cliente en vez de dejarlo sin respuesta. Las reacciones
                        # no merecen respuesta.
                        if msg.get("type") in ("reaction", "unsupported", "system"):
                            continue
                        mensajes.append(
                            MensajeEntrante(
                                telefono=msg.get("from", ""),
                                texto="",
                                mensaje_id=msg.get("id", ""),
                                es_propio=False,
                                contexto={
                                    "evento_id": msg.get("id", ""),
                                    "no_texto": msg.get("type", ""),
                                },
                            )
                        )
                        continue
                    mensajes.append(
                        MensajeEntrante(
                            telefono=msg.get("from", ""),
                            texto=(msg.get("text") or {}).get("body", ""),
                            mensaje_id=msg.get("id", ""),
                            # Meta solo entrega mensajes entrantes por este canal
                            es_propio=False,
                            contexto={
                                "evento_id": msg.get("id", ""),
                                # Si el mensaje "responde" (cita) a otro, aca viene el id del
                                # citado. Asi el equipo contesta citando un aviso.
                                "respondiendo_a": (msg.get("context") or {}).get("id", ""),
                            },
                        )
                    )
        return mensajes

    # ── Enviar ───────────────────────────────────────────────────────────

    async def enviar_mensaje(
        self, telefono: str, mensaje: str, contexto: dict | None = None
    ) -> bool:
        """
        Envia un mensaje de texto por la Cloud API.

        Si se pasa un dict en "contexto", al enviar bien se le agrega "wamid" (el id del
        mensaje enviado en WhatsApp): sirve para reconocer cuando el equipo cita un aviso.
        """
        payload = {
            "messaging_product": "whatsapp",
            "to": telefono,
            "type": "text",
            "text": {"body": mensaje},
        }
        wamid = await self._post_mensaje(payload)
        if wamid is None:
            return False
        if contexto is not None:
            contexto["wamid"] = wamid
        return True

    async def enviar_plantilla(
        self, telefono: str, nombre: str, parametros: list[str], idioma: str = "es",
        contexto: dict | None = None,
    ) -> bool:
        """
        Envia una plantilla aprobada por Meta. Es la unica forma de escribirle a alguien
        que no ha escrito en las ultimas 24 horas. Los parametros llenan {{1}}, {{2}}...
        """
        # Meta rechaza parametros con saltos de linea, tabuladores o muchos espacios seguidos
        limpios = [" ".join(str(p).split())[:500] or "-" for p in parametros]
        payload = {
            "messaging_product": "whatsapp",
            "to": telefono,
            "type": "template",
            "template": {
                "name": nombre,
                "language": {"code": idioma},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": p} for p in limpios],
                    }
                ],
            },
        }
        wamid = await self._post_mensaje(payload)
        if wamid is None:
            return False
        if contexto is not None:
            contexto["wamid"] = wamid
        return True

    async def _post_mensaje(self, payload: dict) -> str | None:
        """POST a /messages. Retorna el wamid si salio bien, None si fallo."""
        if not self.access_token or not self.phone_number_id:
            logger.error("No se puede enviar: faltan META_ACCESS_TOKEN o META_PHONE_NUMBER_ID")
            return None

        url = f"https://graph.facebook.com/{self.api_version}/{self.phone_number_id}/messages"

        try:
            async with httpx.AsyncClient(timeout=30.0) as cliente:
                r = await cliente.post(
                    url,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self.access_token}",
                        "Content-Type": "application/json",
                    },
                )
        except httpx.HTTPError as e:
            logger.error(f"Error de red hablando con Meta: {e}")
            return None

        if r.status_code == 200:
            try:
                return (r.json().get("messages") or [{}])[0].get("id") or ""
            except (ValueError, AttributeError):
                return ""

        logger.error(f"Meta rechazo el envio [{r.status_code}]: {r.text[:500]}")
        return None

    # ── Diagnostico ──────────────────────────────────────────────────────

    async def verificar_conexion(self) -> tuple[bool, str]:
        """Lee el numero desde la Graph API para confirmar que el token sirve."""
        if not self.access_token or not self.phone_number_id:
            return False, "Faltan META_ACCESS_TOKEN o META_PHONE_NUMBER_ID"

        try:
            async with httpx.AsyncClient(timeout=15.0) as cliente:
                r = await cliente.get(
                    f"https://graph.facebook.com/{self.api_version}/{self.phone_number_id}",
                    params={"fields": "display_phone_number,verified_name,quality_rating"},
                    headers={"Authorization": f"Bearer {self.access_token}"},
                )
        except httpx.HTTPError as e:
            return False, f"No se pudo contactar a Meta: {e}"

        if r.status_code != 200:
            return False, f"Meta respondio {r.status_code}: {r.text[:200]}"

        datos = r.json()
        return True, (
            f"Numero {datos.get('display_phone_number', '?')} conectado "
            f"(calidad: {datos.get('quality_rating', '?')})"
        )
