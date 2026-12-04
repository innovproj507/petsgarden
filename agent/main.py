# agent/main.py — Servidor FastAPI + Webhook de WhatsApp
# Generado por AgentKit

"""
Servidor principal del agente.
Funciona con cualquier proveedor (Zernio, Meta) gracias a la capa de providers.
"""

import asyncio
import logging
import os
from collections import defaultdict
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse

from agent.admin import router as admin_router
from agent.brain import generar_respuesta, obtener_mensaje_error
from agent.memory import (
    cliente_de_aviso,
    esta_pausado,
    guardar_aviso,
    guardar_mensaje,
    inicializar_db,
    liberar_evento,
    limpiar_eventos_viejos,
    marcar_evento_procesado,
    obtener_historial,
    pausar_conversacion,
    reanudar_conversacion,
)
from agent.providers import obtener_proveedor
from agent.providers.base import MensajeEntrante

load_dotenv()

ENVIRONMENT = os.getenv("ENVIRONMENT", "development")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("agentkit")
# En desarrollo queremos el detalle de NUESTRO agente, no el de las librerias.
# Poner el nivel raiz en DEBUG llena la terminal de ruido de aiosqlite y httpx
# y hace imposible leer lo que hizo el agente.
logger.setLevel(logging.DEBUG if ENVIRONMENT == "development" else logging.INFO)

PORT = int(os.getenv("PORT", "8000"))

# Numero de WhatsApp del equipo. Se le avisa cuando el bot no supo responder o
# cuando un cliente completa los datos de una cotizacion/cita — Meta Cloud API
# directo no trae ninguna bandeja de mensajes para humanos (ver /admin), asi que
# esto es lo que reemplaza la notificacion.
# Solo digitos, sin "+" ni espacios: asi se compara contra el "from" que manda Meta.
STAFF_WHATSAPP = "".join(c for c in os.getenv("STAFF_WHATSAPP", "") if c.isdigit())
# Plantilla aprobada por Meta para avisar cuando el equipo no ha escrito en las ultimas
# 24 h (fuera de esa ventana WhatsApp solo deja mandar plantillas). Ver OPERACIONES.md.
PLANTILLA_AVISO = os.getenv("META_TEMPLATE_AVISO", "")
PLANTILLA_IDIOMA = os.getenv("META_TEMPLATE_LANG") or "es"
if not STAFF_WHATSAPP:
    logger.warning(
        "STAFF_WHATSAPP no esta configurado: nadie va a recibir el aviso cuando el "
        "bot necesite ayuda humana."
    )

# Un candado por numero de telefono. En WhatsApp es normal que alguien mande "hola" y
# medio segundo despues la pregunta de verdad: sin esto los dos mensajes se procesarian
# en paralelo, los dos leerian el mismo historial y las escrituras quedarian intercaladas.
_candados: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

# Si la configuracion esta mal, guardamos el error y lo mostramos en el health check,
# en vez de reventar en el import y dejar a Railway reiniciando el contenedor a ciegas.
proveedor = None
error_configuracion: str | None = None
try:
    proveedor = obtener_proveedor()
except Exception as e:  # noqa: BLE001 — cualquier problema de configuracion
    error_configuracion = str(e)

# Resultado del chequeo de credenciales que se hace al arrancar. Se expone en el health
# check: que el servidor conteste no significa que el agente pueda responder por WhatsApp.
estado_proveedor: dict = {"ok": None, "detalle": "sin verificar"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Prepara la base de datos y chequea el proveedor al arrancar."""
    await inicializar_db()
    await limpiar_eventos_viejos()
    logger.info("Base de datos lista")
    logger.info(f"Servidor AgentKit escuchando en el puerto {PORT}")

    global estado_proveedor
    if proveedor is not None:
        logger.info(f"Proveedor de WhatsApp: {proveedor.__class__.__name__}")
        ok, detalle = await proveedor.verificar_conexion()
        estado_proveedor = {"ok": ok, "detalle": detalle}
        logger.info(f"Conexion con el proveedor: {'OK' if ok else 'ERROR'} — {detalle}")
    else:
        logger.error(f"Proveedor de WhatsApp NO configurado: {error_configuracion}")

    yield


# En produccion no se expone la documentacion interactiva (/docs, /redoc, /openapi.json):
# le muestra a cualquiera el mapa completo de endpoints del agente.
_docs = {} if ENVIRONMENT != "production" else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title="AgentKit — WhatsApp AI Agent", version="2.0.0", lifespan=lifespan, **_docs)
app.include_router(admin_router)


@app.get("/")
async def health_check():
    """Endpoint de salud para Railway y monitoreo."""
    if error_configuracion:
        return {"status": "error", "service": "agentkit", "detalle": error_configuracion}

    # Se responde 200 aunque las credenciales esten mal, para que Railway no marque el
    # deploy como caido y puedas leer el diagnostico. El detalle esta en el cuerpo.
    return {
        "status": "ok" if estado_proveedor["ok"] else "degradado",
        "service": "agentkit",
        "proveedor": proveedor.__class__.__name__ if proveedor else None,
        "conexion": estado_proveedor,
    }


@app.get("/webhook")
async def webhook_verificacion(request: Request):
    """Verificacion GET del webhook. La pide Meta; para Zernio no hace nada."""
    if proveedor is None:
        raise HTTPException(status_code=503, detail=error_configuracion or "Proveedor no configurado")

    respuesta = await proveedor.validar_webhook(request)
    if respuesta is not None:
        return PlainTextResponse(respuesta)

    # Meta pide un 403 cuando manda hub.mode=subscribe y el verify_token no coincide.
    # Devolverle 200 le hace creer que la URL quedo verificada cuando no es cierto.
    if request.query_params.get("hub.mode") == "subscribe":
        raise HTTPException(status_code=403, detail="Verify token incorrecto")

    return {"status": "ok"}


@app.post("/webhook")
async def webhook_handler(request: Request, tareas: BackgroundTasks):
    """
    Recibe los mensajes de WhatsApp.

    Contesta 200 de inmediato y procesa el mensaje en segundo plano.

    Esto NO es un detalle de estilo. Los proveedores esperan un 2xx en unos 5
    segundos y, si no lo reciben, reintentan el mismo evento hasta 7 veces. Como
    llamar a la IA tarda mas que eso, procesar antes de contestar hace que el
    cliente reciba la misma respuesta repetida. Por eso: responder primero,
    trabajar despues.
    """
    if proveedor is None:
        raise HTTPException(status_code=503, detail=error_configuracion or "Proveedor no configurado")

    if not await proveedor.verificar_firma(request):
        raise HTTPException(status_code=401, detail="Firma del webhook invalida")

    try:
        mensajes = await proveedor.parsear_webhook(request)
    except Exception as e:  # noqa: BLE001
        # Un payload raro no debe hacer que el proveedor reintente para siempre
        logger.error(f"No se pudo leer el webhook: {e}")
        return {"status": "ignorado"}

    encolados = 0
    for msg in mensajes:
        if msg.es_propio:
            continue

        # Audio, foto, ubicacion...: el bot solo lee texto. Se le avisa al cliente una vez
        # por mensaje (con el mismo control de duplicados) en vez de ignorarlo en silencio.
        if msg.contexto.get("no_texto") and not msg.texto.strip():
            evento_id = msg.contexto.get("evento_id") or msg.mensaje_id
            if evento_id and not await marcar_evento_procesado(evento_id):
                continue
            if not (STAFF_WHATSAPP and msg.telefono == STAFF_WHATSAPP):
                tareas.add_task(responder_no_texto, msg)
            continue

        if not msg.texto.strip():
            continue

        # La entrega es "al menos una vez": el mismo evento puede llegar dos veces
        evento_id = msg.contexto.get("evento_id") or msg.mensaje_id
        if evento_id and not await marcar_evento_procesado(evento_id):
            logger.info(f"Evento repetido, se ignora: {evento_id}")
            continue

        # Mensajes del equipo (el numero de STAFF_WHATSAPP): no son clientes, son
        # instrucciones para el bot (responderle a un cliente citando un aviso).
        if STAFF_WHATSAPP and msg.telefono == STAFF_WHATSAPP:
            logger.info(f"Mensaje del equipo: {msg.texto}")
            tareas.add_task(procesar_mensaje_equipo, msg)
            encolados += 1
            continue

        logger.info(f"Mensaje de {msg.telefono}: {msg.texto}")
        tareas.add_task(procesar_mensaje, msg)
        encolados += 1

    return {"status": "ok", "encolados": encolados}


async def avisar_al_equipo(telefono_cliente: str, mensaje_cliente: str, respuesta: str | None):
    """
    Le manda un WhatsApp a STAFF_WHATSAPP cuando una conversacion necesita que una
    persona la revise: el bot no supo responder, el cliente completo los datos de una
    cotizacion o cita (ver MARCA_SEGUIMIENTO en brain.py), o el cliente escribio en una
    conversacion que ya atiende una persona (respuesta=None).

    El equipo contesta CITANDO este aviso: se guarda su id (wamid) para saber a que
    cliente corresponde (ver procesar_mensaje_equipo).
    """
    if not STAFF_WHATSAPP:
        logger.warning(f"No se pudo avisar por {telefono_cliente}: falta STAFF_WHATSAPP")
        return

    if respuesta is None:
        aviso = (
            f"💬 {telefono_cliente} escribió:\n{mensaje_cliente}\n\n"
            "Responde citando este mensaje para contestarle."
        )
    else:
        aviso = (
            "🔔 Seguimiento en Pets Garden\n\n"
            f"Cliente: {telefono_cliente}\n"
            f"Mensaje: {mensaje_cliente}\n\n"
            f"El bot respondio: {respuesta}\n\n"
            "Responde citando este aviso para contestarle al cliente."
        )

    ctx: dict = {}
    enviado = await proveedor.enviar_mensaje(STAFF_WHATSAPP, aviso, ctx)

    # Si el texto libre falla (normalmente porque pasaron mas de 24 h desde que el equipo
    # le escribio al bot), se usa la plantilla aprobada, que WhatsApp siempre deja enviar.
    if not enviado and PLANTILLA_AVISO and hasattr(proveedor, "enviar_plantilla"):
        logger.info("Aviso en texto libre rechazado; se reintenta con la plantilla")
        ctx = {}
        enviado = await proveedor.enviar_plantilla(
            STAFF_WHATSAPP, PLANTILLA_AVISO, [telefono_cliente, mensaje_cliente],
            PLANTILLA_IDIOMA, ctx,
        )

    if not enviado:
        logger.error(f"No se pudo enviar el aviso de seguimiento (cliente {telefono_cliente})")
        return
    await guardar_aviso(ctx.get("wamid", ""), telefono_cliente)


AYUDA_EQUIPO = (
    "Para contestarle a un cliente: mantén presionado su aviso (🔔 o 💬), elige Responder "
    "y escribe tu mensaje. El bot se pausa con ese cliente.\n"
    "Para devolverle la conversación al bot: responde al aviso con /bot"
)


async def procesar_mensaje_equipo(msg: MensajeEntrante):
    """
    Atiende un mensaje del numero del equipo. Si CITA un aviso, el texto se reenvia al
    cliente de ese aviso y el bot se pausa con el. Con "/bot" citando un aviso, el bot
    retoma la conversacion.
    """
    async def decir(texto: str):
        await proveedor.enviar_mensaje(STAFF_WHATSAPP, texto)

    try:
        texto = msg.texto.strip()
        cliente = await cliente_de_aviso(msg.contexto.get("respondiendo_a", ""))

        if not cliente:
            await decir(
                "No sé a qué cliente va ese mensaje: cítalo sobre uno de mis avisos.\n\n"
                + AYUDA_EQUIPO
            )
            return

        if texto.lower() in ("/bot", "/reanudar"):
            await reanudar_conversacion(cliente)
            await decir(f"✅ El bot vuelve a atender a {cliente}.")
            return

        # Reenviar a mano pausa el bot, igual que el panel /admin
        enviado = await proveedor.enviar_mensaje(cliente, texto)
        if not enviado:
            await decir(
                f"⚠️ No se pudo enviar a {cliente}. Si pasaron más de 24 h desde su último "
                "mensaje, WhatsApp no deja escribirle."
            )
            return
        await guardar_mensaje(cliente, "assistant", texto)
        await pausar_conversacion(cliente)
        await decir(f"✅ Enviado a {cliente}. El bot queda en pausa con este cliente (/bot para reactivarlo).")
    except Exception as e:  # noqa: BLE001
        logger.exception(f"Error atendiendo el mensaje del equipo: {e}")


MENSAJE_SOLO_TEXTO = (
    "Por ahora solo puedo leer mensajes de texto. ¿Podrías escribirme tu consulta? "
    "Si prefieres, una persona del equipo te atenderá en cuanto pueda."
)


async def responder_no_texto(msg: MensajeEntrante):
    """Contesta a un audio/foto/etc. y, si la conversacion la atiende una persona, avisa al equipo."""
    try:
        if await esta_pausado(msg.telefono):
            await avisar_al_equipo(
                msg.telefono, f"[envio un mensaje de tipo {msg.contexto.get('no_texto')}]", None
            )
            return
        await proveedor.enviar_mensaje(msg.telefono, MENSAJE_SOLO_TEXTO, msg.contexto)
    except Exception as e:  # noqa: BLE001
        logger.exception(f"Error respondiendo a un mensaje no-texto de {msg.telefono}: {e}")


async def procesar_mensaje(msg: MensajeEntrante):
    """
    Genera la respuesta y la manda de vuelta. Corre fuera del ciclo del webhook.

    Se toma un candado por telefono: dos mensajes seguidos del mismo cliente se
    atienden en orden, no en paralelo, para que el historial no se mezcle.
    """
    evento_id = msg.contexto.get("evento_id") or msg.mensaje_id

    async with _candados[msg.telefono]:
        try:
            # Si alguien del equipo tomo esta conversacion desde /admin, el bot no
            # responde solo — pero el mensaje del cliente igual se guarda, para que
            # la persona lo vea en el panel.
            if await esta_pausado(msg.telefono):
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                logger.info(
                    f"Conversacion con {msg.telefono} pausada (la atiende una persona); "
                    "no se responde automaticamente"
                )
                # Sin esto el cliente le contestaria a la persona y nadie se enteraria
                await avisar_al_equipo(msg.telefono, msg.texto, None)
                return

            # El historial se lee ANTES de guardar el mensaje actual: brain.py agrega
            # el mensaje nuevo al final, y asi no queda duplicado.
            historial = await obtener_historial(msg.telefono)
            respuesta, es_respuesta_real, necesita_seguimiento = await generar_respuesta(
                msg.texto, historial
            )

            enviado = await proveedor.enviar_mensaje(msg.telefono, respuesta, msg.contexto)

            if not enviado:
                # El evento se marco como procesado ANTES de llegar hasta aca, para que dos
                # entregas simultaneas no se dupliquen. Si el envio fallo, hay que soltarlo:
                # si no, el reintento del proveedor se descartaria por duplicado y el cliente
                # se quedaria sin respuesta para siempre.
                logger.error(f"No se pudo enviar la respuesta a {msg.telefono}; se libera el evento")
                await liberar_evento(evento_id)
                return

            # Solo se guarda en el historial lo que de verdad es conversacion. Los avisos
            # tecnicos ("estoy teniendo problemas") no son un turno del agente: guardarlos
            # los deja contaminando el contexto de todos los mensajes que vengan despues.
            if es_respuesta_real:
                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await guardar_mensaje(msg.telefono, "assistant", respuesta)

            if necesita_seguimiento:
                await avisar_al_equipo(msg.telefono, msg.texto, respuesta)

            logger.info(f"Respuesta enviada a {msg.telefono}: {respuesta}")

        except Exception as e:  # noqa: BLE001
            logger.exception(f"Error procesando el mensaje de {msg.telefono}: {e}")
            await liberar_evento(evento_id)
            try:
                await proveedor.enviar_mensaje(msg.telefono, obtener_mensaje_error(), msg.contexto)
            except Exception:  # noqa: BLE001
                logger.error("Tampoco se pudo avisarle al cliente del error")
