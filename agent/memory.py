# agent/memory.py — Memoria de conversaciones
# Generado por AgentKit

"""
Guarda el historial de cada conversacion por numero de telefono, y lleva registro de
que eventos de webhook ya se atendieron.

SQLite en local, PostgreSQL en produccion.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from sqlalchemy import DateTime, Integer, String, Text, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

load_dotenv()
logger = logging.getLogger("agentkit")

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./agentkit.db")

# Railway entrega la URL de PostgreSQL con el esquema "postgresql://" (o "postgres://").
# SQLAlchemy en modo asincrono necesita que el driver sea explicito.
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
elif DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+asyncpg://", 1)

# En produccion, SQLite vive dentro del contenedor y el disco del contenedor es efimero:
# cada redespliegue borra el historial de todas las conversaciones. Avisarlo fuerte, porque
# el agente arranca igual y el problema recien se nota cuando un cliente vuelve a escribir.
if DATABASE_URL.startswith("sqlite") and os.getenv("ENVIRONMENT") == "production":
    logger.warning(
        "Estas en produccion con SQLite. El historial se va a borrar en cada redespliegue. "
        "Agrega PostgreSQL y configura DATABASE_URL para que el agente recuerde a sus clientes."
    )

engine = create_async_engine(DATABASE_URL, echo=False, pool_pre_ping=True)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def ahora() -> datetime:
    """Hora actual en UTC, con zona horaria."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Mensaje(Base):
    """Un mensaje del historial de conversacion."""

    __tablename__ = "mensajes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telefono: Mapped[str] = mapped_column(String(50), index=True)
    role: Mapped[str] = mapped_column(String(20))  # "user" o "assistant"
    content: Mapped[str] = mapped_column(Text)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=ahora)


class EventoProcesado(Base):
    """
    Eventos de webhook que ya se atendieron.

    Los proveedores entregan "al menos una vez": el mismo evento puede llegar dos veces.
    Sin esta tabla, el cliente recibiria la misma respuesta repetida.
    """

    __tablename__ = "eventos_procesados"

    evento_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    creado_en: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=ahora, index=True)


class Conversacion(Base):
    """
    Control humano sobre una conversacion. Si esta pausada, el bot deja de responder
    automaticamente — lo usa el panel de /admin cuando alguien del equipo responde a
    mano, para que el bot no le siga contestando al cliente por encima.
    """

    __tablename__ = "conversaciones"

    telefono: Mapped[str] = mapped_column(String(50), primary_key=True)
    pausado: Mapped[bool] = mapped_column(default=False)


class AvisoEquipo(Base):
    """
    Avisos que el bot le mando al equipo. Guarda a que cliente corresponde cada uno
    para que, cuando el equipo CITA el aviso desde su WhatsApp, se sepa a quien contestar.
    """

    __tablename__ = "avisos_equipo"

    wamid: Mapped[str] = mapped_column(String(200), primary_key=True)
    telefono_cliente: Mapped[str] = mapped_column(String(50))
    creado_en: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=ahora, index=True)


async def guardar_aviso(wamid: str, telefono_cliente: str):
    """Recuerda a que cliente corresponde un aviso enviado al equipo."""
    if not wamid:
        return
    async with async_session() as session:
        await session.merge(
            AvisoEquipo(wamid=wamid, telefono_cliente=telefono_cliente, creado_en=ahora())
        )
        await session.commit()


async def cliente_de_aviso(wamid: str) -> str | None:
    """El telefono del cliente al que se refiere un aviso, o None si no se conoce."""
    if not wamid:
        return None
    async with async_session() as session:
        aviso = await session.get(AvisoEquipo, wamid)
        return aviso.telefono_cliente if aviso else None


async def inicializar_db():
    """Crea las tablas si no existen."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def marcar_evento_procesado(evento_id: str) -> bool:
    """
    Registra un evento. Retorna True si es nuevo, False si ya se habia procesado.

    La unicidad la garantiza la base de datos (clave primaria), no una consulta previa:
    asi dos webhooks que llegan al mismo tiempo no pasan los dos.
    """
    if not evento_id:
        return True  # sin id no podemos deduplicar: se procesa

    async with async_session() as session:
        session.add(EventoProcesado(evento_id=evento_id, creado_en=ahora()))
        try:
            await session.commit()
            return True
        except IntegrityError:
            await session.rollback()
            return False


async def liberar_evento(evento_id: str):
    """
    Borra la marca de un evento para que el reintento del proveedor SI se procese.

    Se usa cuando el mensaje se marco como procesado pero despues fallo el envio de la
    respuesta. Sin esto, el reintento se descartaria por duplicado y el cliente se
    quedaria sin respuesta para siempre.
    """
    if not evento_id:
        return
    async with async_session() as session:
        await session.execute(delete(EventoProcesado).where(EventoProcesado.evento_id == evento_id))
        await session.commit()


async def limpiar_eventos_viejos(dias: int = 7):
    """Borra los eventos de hace mas de N dias para que la tabla no crezca sin fin."""
    limite = ahora() - timedelta(days=dias)
    async with async_session() as session:
        resultado = await session.execute(
            delete(EventoProcesado).where(EventoProcesado.creado_en < limite)
        )
        await session.commit()
    if resultado.rowcount:
        logger.info(f"Se limpiaron {resultado.rowcount} eventos de mas de {dias} dias")

    # Los avisos al equipo se conservan mas: se puede citar uno viejo dias despues
    async with async_session() as session:
        await session.execute(
            delete(AvisoEquipo).where(AvisoEquipo.creado_en < ahora() - timedelta(days=60))
        )
        await session.commit()


async def guardar_mensaje(telefono: str, role: str, content: str):
    """Guarda un mensaje en el historial de esa conversacion."""
    async with async_session() as session:
        session.add(Mensaje(telefono=telefono, role=role, content=content, timestamp=ahora()))
        await session.commit()


async def obtener_historial(telefono: str, limite: int = 20) -> list[dict]:
    """
    Devuelve los ultimos N mensajes de una conversacion, en orden cronologico.

    Se ordena por id y no por timestamp: dos mensajes guardados en el mismo instante
    tienen el mismo timestamp, y el orden entre ellos quedaria librado al azar.
    """
    async with async_session() as session:
        resultado = await session.execute(
            select(Mensaje)
            .where(Mensaje.telefono == telefono)
            .order_by(Mensaje.id.desc())
            .limit(limite)
        )
        mensajes = list(resultado.scalars().all())

    mensajes.reverse()  # vienen del mas nuevo al mas viejo: los damos vuelta

    # La API de Claude exige que el historial empiece con un mensaje del usuario.
    # Si por un error anterior quedo un "assistant" suelto al principio, lo sacamos.
    while mensajes and mensajes[0].role != "user":
        mensajes.pop(0)

    return [{"role": m.role, "content": m.content} for m in mensajes]


async def limpiar_historial(telefono: str):
    """Borra todo el historial de una conversacion."""
    async with async_session() as session:
        await session.execute(delete(Mensaje).where(Mensaje.telefono == telefono))
        await session.commit()


async def esta_pausado(telefono: str) -> bool:
    """True si un humano tomo esta conversacion y el bot no debe responder solo."""
    async with async_session() as session:
        conv = await session.get(Conversacion, telefono)
        return bool(conv and conv.pausado)


async def pausar_conversacion(telefono: str):
    """Deja de responder automaticamente en esta conversacion."""
    async with async_session() as session:
        conv = await session.get(Conversacion, telefono)
        if conv:
            conv.pausado = True
        else:
            session.add(Conversacion(telefono=telefono, pausado=True))
        await session.commit()


async def reanudar_conversacion(telefono: str):
    """El bot vuelve a responder automaticamente en esta conversacion."""
    async with async_session() as session:
        conv = await session.get(Conversacion, telefono)
        if conv:
            conv.pausado = False
            await session.commit()


async def listar_conversaciones() -> list[dict]:
    """
    Un renglon por telefono, con su ultimo mensaje y si esta pausada — para el panel
    de /admin. Pensado para el volumen de un negocio chico, no para miles de
    conversaciones simultaneas; si eso llega a pasar, esta consulta se puede optimizar.
    """
    async with async_session() as session:
        resultado = await session.execute(
            select(Mensaje.telefono, func.max(Mensaje.id)).group_by(Mensaje.telefono)
        )
        filas = resultado.all()

        conversaciones = []
        for telefono, ultimo_id in filas:
            ultimo = await session.get(Mensaje, ultimo_id)
            conv = await session.get(Conversacion, telefono)
            conversaciones.append(
                {
                    "telefono": telefono,
                    "ultimo_mensaje": ultimo.content,
                    "ultimo_rol": ultimo.role,
                    "fecha": ultimo.timestamp,
                    "pausado": bool(conv and conv.pausado),
                }
            )

    conversaciones.sort(key=lambda c: c["fecha"], reverse=True)
    return conversaciones


async def obtener_mensajes_admin(telefono: str, limite: int = 200) -> list[dict]:
    """
    Como obtener_historial(), pero con la hora de cada mensaje — para el panel de
    /admin. No se reusa obtener_historial() porque ese esta pensado para el contexto
    que recibe la IA (sin hora, sin el recorte de "empezar por un mensaje del
    usuario") y cambiarle la forma ahi rompería brain.py.
    """
    async with async_session() as session:
        resultado = await session.execute(
            select(Mensaje)
            .where(Mensaje.telefono == telefono)
            .order_by(Mensaje.id.desc())
            .limit(limite)
        )
        mensajes = list(resultado.scalars().all())

    mensajes.reverse()
    return [
        {"role": m.role, "content": m.content, "fecha": m.timestamp.isoformat()}
        for m in mensajes
    ]
