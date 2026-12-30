==============
Runbot Upgrade
==============

Herramientas del pipeline de actualización de versión en runbot. De a poco va a
reunir lo que hoy vive como código de steps en la configuración de runbot.

La prueba de una actualización tiene dos fases:

- **Fase A**: prepara una base en la versión de origen, la manda a
  upgrade.odoo.com y trae la base migrada. Son tres builds: el de origen
  (*origin*) y, colgados de él, el de envío (*send*) y el de bajada (*fetch*).
- **Fase B**: restaura esa base migrada en la versión de destino y la actualiza
  con los módulos y los scripts de esa versión.

Características
===============

- **Bases en un release de GitHub**: el step ``upload-dump-release`` sube al
  release ``base-<versión destino>`` de ``ingadhoc/odoo-upgrade`` las dos bases de
  la nightly y borra las de builds anteriores: la migrada
  (``base-<versión>-<build>.zip``) y la que se mandó a upgrade.odoo.com
  (``base-<versión>-<build>-origin.zip``), en la versión de origen. Son de la misma
  corrida si coincide el número de build. Corre en el
  build de bajada y sube solo si la cadena es de la nightly
  (``Base Pre Upgrade``). Si algo falla, lo anota en el log del build sin cambiar
  su resultado.

- **Fila de upgrade.odoo.com**: upgrade.odoo.com atiende un pedido a la vez y uno
  nuevo archiva el que está en curso. Por eso los pedidos esperan su turno en
  una fila (``runbot.upgrade.request``, menú *Upgrades*):

  - el build de origen (config ``Upgarde db``) prepara la base, la publica como
    ``<dest>-origin.zip`` y entra a la fila en el step ``queue-odoo-upgrade``;
  - el build de envío (config ``Upgrade db: send to Odoo``) restaura ese zip y
    la manda en ``send-db-to-upgrade``;
  - el build de bajada (config ``Upgrade db: fetch from Odoo``) la trae en
    ``get-db-from-odoo``, la normaliza, la sube al release y crea la Fase B.

  Cada build deja creado al siguiente como hijo del de origen, en estado
  ``waiting``, sin host y sin ocupar lugar. La Fase B se ve en el primer build: en
  un PR cuelga del orquestador, al lado del de origen; en la nightly, del de
  origen, que es el primero. Relanzar el de origen mata a su Fase B si sigue
  corriendo y hace que deje de contar en el resultado. Un cron cada 5 min le da el turno
  al pedido más viejo y pasa su build de envío a ``pending``, le pregunta a
  upgrade.odoo.com cómo va el que está allá y, cuando termina, hace lo mismo
  con el de bajada. En su vuelta siguiente cierra los builds en espera de una
  cadena que alguien mató o relanzó. Los demás builds de runbot no pasan por la
  fila.

  El turno se libera al bajar la base. Si los de adelante no entran en una hora,
  el pedido corta apenas llega; si pasa una hora en la fila, también.
  Un relanzamiento del build de bajada con la base ya bajada la reusa sin
  pedírsela de nuevo a Odoo, y la Fase B anterior deja de contar en el
  resultado.

  La Fase B de la nightly usa la punta de la rama base de cada repo del trigger
  de la versión de destino, también de uno recién sumado. Si no se puede crear, el build de
  bajada queda en verde y el motivo va al canal del equipo.

  El aviso de ``notify-nightly-ko`` usa el webhook del parámetro de sistema
  ``runbot_upgrade.nightly_ko_webhook``; sin él, no avisa.

Créditos
========

**Adhoc SA** - www.adhoc.com.ar
