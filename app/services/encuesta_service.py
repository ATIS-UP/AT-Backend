"""service layer for survey admin management (CRUD, publishing, results)."""
import re
import uuid
from datetime import datetime
from datetime import UTC as tz_utc
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import func

from app.exceptions import EntityNotFoundError, ValidationError, DuplicateEntityError
from app.models.alerta import Encuesta, RespuestaEncuesta
from app.models.estudiante import Estudiante, EstadoEstudiante
from app.utils.audit import AuditService

TIPOS_PREGUNTA = {"opcion_multiple", "opcion_multiple_multi", "texto_libre", "escala_likert", "fecha", "ABIERTA"}
TIPOS_TEXTO = ("texto_libre", "fecha")
_FECHA_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")


def es_fecha_valida(valor) -> bool:
    """true when valor is a real calendar date in DD/MM/AAAA format."""
    if not isinstance(valor, str) or not _FECHA_RE.match(valor.strip()):
        return False
    try:
        datetime.strptime(valor.strip(), "%d/%m/%Y")
    except ValueError:
        return False
    return True


def _es_vacio(valor) -> bool:
    if valor is None:
        return True
    if isinstance(valor, str):
        return not valor.strip()
    if isinstance(valor, list):
        return len(valor) == 0
    return False


class EncuestaService:
    """handles crud, publishing, response collection, and result aggregation for surveys."""

    def __init__(self, db: Session):
        self.db = db

    def listar(self, pagina: int, por_pagina: int, estado: Optional[str] = None) -> tuple[list, int]:
        query = self.db.query(Encuesta)
        if estado:
            query = query.filter(Encuesta.estado == estado)

        total = query.count()
        encuestas = (
            query.order_by(Encuesta.created_at.desc())
            .offset((pagina - 1) * por_pagina)
            .limit(por_pagina)
            .all()
        )
        if not encuestas:
            return [], total

        encuesta_ids = [encuesta.id for encuesta in encuestas]
        conteos = (
            self.db.query(
                RespuestaEncuesta.encuesta_id,
                func.count(func.distinct(RespuestaEncuesta.estudiante_id)).label("total"),
            )
            .filter(RespuestaEncuesta.encuesta_id.in_(encuesta_ids))
            .group_by(RespuestaEncuesta.encuesta_id)
            .all()
        )
        respuestas_por_encuesta = {
            encuesta_id: cantidad for encuesta_id, cantidad in conteos
        }

        resultado = []
        for encuesta in encuestas:
            datos = self._to_dict(encuesta)
            datos["total_respuestas"] = respuestas_por_encuesta.get(encuesta.id, 0)
            resultado.append(datos)

        return resultado, total

    def obtener(self, encuesta_id: str) -> dict:
        return self._to_dict(self._get_or_raise(encuesta_id))

    def crear(self, data: dict, usuario_id: str) -> dict:
        preguntas = data.get("preguntas", [])
        for i, p in enumerate(preguntas):
            if p.get("id") is None:
                p["id"] = i + 1
        self._validar_preguntas(preguntas)
        fecha_fin = data.get("fecha_fin")
        if isinstance(fecha_fin, str):
            fecha_fin = datetime.fromisoformat(fecha_fin.replace("Z", "+00:00"))
        if fecha_fin and fecha_fin.tzinfo is None:
            fecha_fin = fecha_fin.replace(tzinfo=tz_utc)
        if fecha_fin and fecha_fin < datetime.now(tz_utc):
            raise ValidationError("La fecha de cierre debe ser posterior a la fecha actual")

        encuesta = Encuesta(
            id=uuid.uuid4(), titulo=data["titulo"], descripcion=data.get("descripcion"),
            preguntas=preguntas, estado="BORRADOR", periodo=data.get("periodo"), fecha_fin=fecha_fin,
        )
        self.db.add(encuesta)
        self.db.flush()
        self.db.refresh(encuesta)
        AuditService.log_crear(
            db=self.db, usuario_id=usuario_id, entidad="Encuesta",
            entidad_id=str(encuesta.id), datos={"titulo": encuesta.titulo, "num_preguntas": len(preguntas)},
        )
        self.db.commit()
        return self._to_dict(encuesta)

    def actualizar(self, encuesta_id: str, data: dict, usuario_id: str) -> dict:
        encuesta = self._get_or_raise(encuesta_id)
        if encuesta.estado not in ("BORRADOR", "PUBLICADA"):
            raise ValidationError("Solo se pueden editar encuestas en estado BORRADOR o PUBLICADA")
        datos_anteriores = self._to_dict(encuesta)

        if encuesta.estado == "BORRADOR":
            if "titulo" in data:
                encuesta.titulo = data["titulo"]
            if "descripcion" in data:
                encuesta.descripcion = data["descripcion"]
            if "preguntas" in data:
                preguntas = data["preguntas"]
                for i, p in enumerate(preguntas):
                    if p.get("id") is None:
                        p["id"] = i + 1
                self._validar_preguntas(preguntas)
                encuesta.preguntas = preguntas
            if "periodo" in data:
                encuesta.periodo = data["periodo"]
        if "fecha_fin" in data:
            fecha_fin = data["fecha_fin"]
            if fecha_fin is None:
                encuesta.fecha_fin = None
            elif isinstance(fecha_fin, str):
                encuesta.fecha_fin = datetime.fromisoformat(fecha_fin.replace("Z", "+00:00"))
            else:
                encuesta.fecha_fin = fecha_fin

        AuditService.log_actualizar(
            db=self.db, usuario_id=usuario_id, entidad="Encuesta",
            entidad_id=str(encuesta.id), datos_anteriores=datos_anteriores, datos_nuevos=self._to_dict(encuesta),
        )
        self.db.commit()
        self.db.refresh(encuesta)
        return self._to_dict(encuesta)

    def procesar_vencimientos(self) -> dict:
        ahora = datetime.now(tz_utc)
        candidatas = (
            self.db.query(Encuesta)
            .filter(Encuesta.estado == "PUBLICADA", Encuesta.fecha_fin.isnot(None), Encuesta.fecha_fin <= ahora)
            .all()
        )
        procesadas = len(candidatas)
        cerradas = 0
        for encuesta in candidatas:
            datos_anteriores = {"estado": encuesta.estado, "fecha_fin": (encuesta.fecha_fin.isoformat() if encuesta.fecha_fin else None)}
            encuesta.estado = "CERRADA"
            cerradas += 1
            AuditService.log_actualizar(
                db=self.db, usuario_id=None, entidad="Encuesta", entidad_id=str(encuesta.id),
                datos_anteriores=datos_anteriores, datos_nuevos={"estado": "CERRADA", "motivo": "vencimiento_fecha_fin"},
            )
        self.db.commit()
        return {"cerradas": cerradas, "procesadas": procesadas, "fecha_referencia": ahora.isoformat()}

    def eliminar(self, encuesta_id: str, usuario_id: str) -> None:
        encuesta = self._get_or_raise(encuesta_id)
        datos_eliminados = self._to_dict(encuesta)
        AuditService.log_eliminar(
            db=self.db, usuario_id=usuario_id, entidad="Encuesta",
            entidad_id=str(encuesta.id), datos_eliminados=datos_eliminados,
        )
        self.db.delete(encuesta)
        self.db.commit()

    def duplicar(self, encuesta_id: str, usuario_id: str) -> dict:
        original = self._get_or_raise(encuesta_id)
        if original.estado not in ("PUBLICADA", "CERRADA"):
            raise ValidationError("Solo se pueden duplicar encuestas en estado PUBLICADA o CERRADA")
        preguntas_originales = original.preguntas or []
        nuevas_preguntas = [{**p, "id": i + 1} for i, p in enumerate(preguntas_originales)]
        clon = Encuesta(
            id=uuid.uuid4(), titulo=f"{original.titulo} (copia)", descripcion=original.descripcion,
            preguntas=nuevas_preguntas, estado="BORRADOR", periodo=original.periodo,
            fecha_inicio=None, fecha_fin=None, es_publica=False,
        )
        self.db.add(clon)
        self.db.flush()
        self.db.refresh(clon)
        AuditService.log_crear(
            db=self.db, usuario_id=usuario_id, entidad="Encuesta", entidad_id=str(clon.id),
            datos={"titulo": clon.titulo, "num_preguntas": len(nuevas_preguntas), "duplicado_de": str(original.id)},
        )
        self.db.commit()
        return self._to_dict(clon)

    def publicar(self, encuesta_id: str, usuario_id: str) -> dict:
        encuesta = self._get_or_raise(encuesta_id)
        if encuesta.estado != "BORRADOR":
            raise ValidationError("Solo se pueden publicar encuestas en estado BORRADOR")
        preguntas = encuesta.preguntas or []
        if len(preguntas) < 1:
            raise ValidationError("La encuesta debe tener al menos una pregunta para ser publicada")
        if encuesta.fecha_fin and encuesta.fecha_fin.replace(tzinfo=tz_utc) < datetime.now(tz_utc):
            raise ValidationError("La fecha de cierre debe ser posterior a la fecha actual")
        encuesta.estado = "PUBLICADA"
        encuesta.fecha_inicio = datetime.now(tz_utc)
        AuditService.log_actualizar(
            db=self.db, usuario_id=usuario_id, entidad="Encuesta",
            entidad_id=str(encuesta.id), datos_anteriores={"estado": "BORRADOR"}, datos_nuevos={"estado": "PUBLICADA"},
        )
        self.db.commit()
        self.db.refresh(encuesta)
        return self._to_dict(encuesta)

    def cerrar(self, encuesta_id: str, usuario_id: str) -> dict:
        encuesta = self._get_or_raise(encuesta_id)
        if encuesta.estado != "PUBLICADA":
            raise ValidationError("Solo se pueden cerrar encuestas en estado PUBLICADA")
        encuesta.estado = "CERRADA"
        encuesta.fecha_fin = datetime.now(tz_utc)
        AuditService.log_actualizar(
            db=self.db, usuario_id=usuario_id, entidad="Encuesta",
            entidad_id=str(encuesta.id), datos_anteriores={"estado": "PUBLICADA"}, datos_nuevos={"estado": "CERRADA"},
        )
        self.db.commit()
        self.db.refresh(encuesta)
        return self._to_dict(encuesta)

    def registrar_respuesta(
        self, encuesta_id: str, estudiante_id: str, respuestas: list, usuario_id: Optional[str] = None,
    ) -> dict:
        """store a student's answers; usuario_id is set when staff registers it on the student's behalf."""
        encuesta = self._get_or_raise(encuesta_id)
        if encuesta.estado != "PUBLICADA":
            raise ValidationError("Solo se pueden responder encuestas en estado PUBLICADA")
        estudiante = self.db.query(Estudiante).filter(Estudiante.id == estudiante_id).first()
        if not estudiante:
            raise EntityNotFoundError("Estudiante", estudiante_id)
        if estudiante.estado != EstadoEstudiante.ACTIVO:
            raise ValidationError(f"Los estudiantes en estado {estudiante.estado.value} no pueden responder encuestas")
        existing = (
            self.db.query(RespuestaEncuesta)
            .filter(RespuestaEncuesta.encuesta_id == encuesta.id, RespuestaEncuesta.estudiante_id == estudiante_id)
            .first()
        )
        if existing:
            raise DuplicateEntityError(entity="RespuestaEncuesta", field="estudiante_id", value=estudiante_id)
        self._validar_respuestas(encuesta.preguntas or [], respuestas)
        respuesta = RespuestaEncuesta(id=uuid.uuid4(), encuesta_id=encuesta.id, estudiante_id=estudiante_id, respuestas=respuestas)
        self.db.add(respuesta)
        if usuario_id:
            self.db.flush()
            AuditService.log_crear(
                db=self.db, usuario_id=usuario_id, entidad="RespuestaEncuesta", entidad_id=str(respuesta.id),
                datos={"encuesta_id": str(encuesta.id), "estudiante_id": str(estudiante_id), "registrada_por_admin": True},
            )
        self.db.commit()
        self.db.refresh(respuesta)
        return self._respuesta_to_dict(respuesta)

    def obtener_resultados(self, encuesta_id: str) -> dict:
        encuesta = self._get_or_raise(encuesta_id)
        respuestas = self.db.query(RespuestaEncuesta).filter(RespuestaEncuesta.encuesta_id == encuesta.id).all()
        preguntas = encuesta.preguntas or []
        resultados_por_pregunta = []
        for pregunta in preguntas:
            pregunta_id = pregunta.get("id")
            tipo = pregunta.get("tipo", "texto_libre")
            texto = pregunta.get("texto", "")
            answers = []
            for r in respuestas:
                resp_data = r.respuestas
                if isinstance(resp_data, list):
                    for item in resp_data:
                        if item.get("pregunta_id") == pregunta_id:
                            answers.append(item.get("valor"))
                            break
                elif isinstance(resp_data, dict):
                    val = resp_data.get(str(pregunta_id))
                    if val is not None:
                        answers.append(val)
            resultado = {"pregunta_id": pregunta_id, "texto": texto, "tipo": tipo, "total_respuestas": len(answers)}
            if tipo in ("opcion_multiple", "opcion_multiple_multi"):
                distribucion = {}
                for a in answers:
                    if isinstance(a, str):
                        distribucion[a] = distribucion.get(a, 0) + 1
                    elif isinstance(a, list):
                        for opt in a:
                            distribucion[opt] = distribucion.get(opt, 0) + 1
                resultado["distribucion"] = distribucion
                resultado["promedio"] = None
            elif tipo == "escala_likert":
                numeric_vals = []
                for a in answers:
                    try:
                        numeric_vals.append(float(a))
                    except (TypeError, ValueError):
                        continue
                promedio = sum(numeric_vals) / len(numeric_vals) if numeric_vals else None
                distribucion = {}
                for v in numeric_vals:
                    distribucion[str(int(v))] = distribucion.get(str(int(v)), 0) + 1
                resultado["promedio"] = promedio
                resultado["distribucion"] = distribucion
            elif tipo in TIPOS_TEXTO:
                resultado["respuestas_texto"] = answers
                resultado["distribucion"] = None
                resultado["promedio"] = None
            else:
                resultado["distribucion"] = None
                resultado["promedio"] = None
            resultados_por_pregunta.append(resultado)
        return {"encuesta_id": str(encuesta.id), "titulo": encuesta.titulo, "total_respuestas": len(respuestas),
                "resultados_por_pregunta": resultados_por_pregunta}

    # -- private helpers --

    def _get_or_raise(self, encuesta_id: str) -> Encuesta:
        encuesta = self.db.query(Encuesta).filter(Encuesta.id == encuesta_id).first()
        if not encuesta:
            raise EntityNotFoundError("Encuesta", encuesta_id)
        return encuesta

    def _validar_preguntas(self, preguntas: list) -> None:
        for i, pregunta in enumerate(preguntas):
            if not isinstance(pregunta, dict):
                raise ValidationError(f"La pregunta en posicion {i} debe ser un objeto")
            if "texto" not in pregunta:
                raise ValidationError(f"La pregunta en posicion {i} debe tener un campo 'texto'")
            tipo = pregunta.get("tipo", "texto_libre")
            if tipo not in TIPOS_PREGUNTA:
                raise ValidationError(f"Tipo de pregunta invalido: '{tipo}'. Tipos validos: {', '.join(sorted(TIPOS_PREGUNTA))}")
            if tipo == "opcion_multiple":
                opciones = pregunta.get("opciones")
                if not opciones or not isinstance(opciones, list) or len(opciones) < 2:
                    raise ValidationError(f"La pregunta en posicion {i} de tipo {tipo} debe tener al menos 2 opciones")

    def _validar_respuestas(self, preguntas: list, respuestas: list) -> None:
        """enforce required questions and per-type formats (fecha -> DD/MM/AAAA)."""
        if not isinstance(respuestas, list):
            raise ValidationError("El formato de las respuestas no es válido")
        valores = {r.get("pregunta_id"): r.get("valor") for r in respuestas if isinstance(r, dict)}
        for num, pregunta in enumerate(preguntas, start=1):
            if not isinstance(pregunta, dict) or pregunta.get("editable", True) is False:
                continue
            valor = valores.get(pregunta.get("id"))
            if _es_vacio(valor):
                if pregunta.get("requerida", True):
                    raise ValidationError(f"La pregunta {num} es obligatoria")
                continue
            if pregunta.get("tipo") == "fecha" and not es_fecha_valida(valor):
                raise ValidationError(f"La pregunta {num} debe ser una fecha válida con formato DD/MM/AAAA")

    def _to_dict(self, encuesta: Encuesta) -> dict:
        return {
            "id": str(encuesta.id), "titulo": encuesta.titulo, "descripcion": encuesta.descripcion,
            "preguntas": encuesta.preguntas or [], "estado": encuesta.estado, "periodo": encuesta.periodo,
            "fecha_inicio": (encuesta.fecha_inicio.isoformat() if encuesta.fecha_inicio else None),
            "fecha_fin": (encuesta.fecha_fin.isoformat() if encuesta.fecha_fin else None),
            "es_publica": encuesta.es_publica,
            "created_at": (encuesta.created_at.isoformat() if encuesta.created_at else None),
            "updated_at": (encuesta.updated_at.isoformat() if encuesta.updated_at else None),
        }

    def _respuesta_to_dict(self, respuesta: RespuestaEncuesta) -> dict:
        return {
            "id": str(respuesta.id), "encuesta_id": str(respuesta.encuesta_id),
            "estudiante_id": str(respuesta.estudiante_id), "respuestas": respuesta.respuestas,
            "created_at": (respuesta.created_at.isoformat() if respuesta.created_at else None),
        }
