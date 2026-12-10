"""Lenguaje del actor según su sexo.

El estándar del despacho está redactado en masculino («fui contratado», «el
suscrito», «el actor»). El adaptador expone `Cliente.genero` como
`datos['actor_sexo']` ('F' o 'M'); cuando es 'F' el escrito debe decir «fui
contratada», «la suscrita», «la actora».

Se usa en los capítulos que nombran al actor (`hechos` y `pruebas`). El resto
del escrito (proemio, prestaciones, derecho) no lo nombra en masculino.
"""


class Lenguaje:
    """Variantes masculino/femenino de las fórmulas fijas del escrito."""

    def __init__(self, datos: dict):
        self.femenino = str(datos.get('actor_sexo') or 'M').upper() == 'F'

    def o(self, masculino: str, femenino: str) -> str:
        return femenino if self.femenino else masculino

    # ─── El actor ─────────────────────────────────────────────────────────
    @property
    def actor(self) -> str:
        return self.o('el actor', 'la actora')

    @property
    def Actor(self) -> str:
        return self.o('El actor', 'La actora')

    @property
    def actor_hoy(self) -> str:
        return self.o('el hoy actor', 'la hoy actora')

    @property
    def del_actor(self) -> str:
        return self.o('del actor', 'de la actora')

    @property
    def suscrito(self) -> str:
        return self.o('el suscrito', 'la suscrita')

    @property
    def Suscrito(self) -> str:
        return self.o('El suscrito', 'La suscrita')

    @property
    def del_suscrito(self) -> str:
        return self.o('del suscrito', 'de la suscrita')

    @property
    def suscrito_actor(self) -> str:
        return self.o('el suscrito actor', 'la suscrita actora')

    # ─── El trabajador ────────────────────────────────────────────────────
    @property
    def trabajador(self) -> str:
        return self.o('el trabajador', 'la trabajadora')

    @property
    def al_trabajador(self) -> str:
        return self.o('al trabajador', 'a la trabajadora')

    @property
    def empleado(self) -> str:
        return self.o('el empleado', 'la empleada')

    @property
    def al_empleado(self) -> str:
        return self.o('al empleado', 'a la empleada')

    @property
    def empleado_suyo(self) -> str:
        return self.o('empleado', 'empleada')

    # ─── Adjetivos ────────────────────────────────────────────────────────
    @property
    def contratado(self) -> str:
        return self.o('contratado', 'contratada')

    @property
    def separado(self) -> str:
        return self.o('separado', 'separada')

    @property
    def sujeto(self) -> str:
        return self.o('sujeto', 'sujeta')

    @property
    def admitido(self) -> str:
        return self.o('admitido', 'admitida')

    @property
    def apto(self) -> str:
        return self.o('apto', 'apta')

    @property
    def supeditado(self) -> str:
        return self.o('supeditado', 'supeditada')
