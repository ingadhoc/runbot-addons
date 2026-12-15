==============
Runbot Upgrade
==============

Herramientas del pipeline de actualización de versión en runbot. De a poco va a
reunir lo que hoy vive como código de steps en la configuración de runbot.

Características
===============

- **Base migrada en un release de GitHub**: el step ``upload-dump-release`` sube
  la base migrada de la Fase A de la nightly al release
  ``base-<versión destino>`` de ``ingadhoc/odoo-upgrade`` y borra los dumps de
  builds anteriores. Corre en el build de bajada y sube solo si la cadena es de
  la nightly (``Base Pre Upgrade``). Si algo falla, lo anota en el log del build
  sin cambiar su resultado.

- **Fila de upgrade.odoo.com**: upgrade.odoo.com atiende un pedido a la vez y uno
  nuevo archiva el que está en curso. Cada Fase A pide turno en una fila
  (``runbot.upgrade.request``, menú *Upgrades*) y se parte en tres builds:

  - la Fase A (config ``Upgarde db``) prepara la base, la publica como
    ``<dest>-origin.zip`` y entra a la fila en el step ``queue-odoo-upgrade``;
  - el build de envío (config ``Upgrade db: send to Odoo``) restaura ese zip y
    la manda en ``send-db-to-upgrade``;
  - el build de bajada (config ``Upgrade db: fetch from Odoo``) la trae en
    ``get-db-from-odoo``, la normaliza, la sube al release y crea la Fase B.

  Cada build deja creado al siguiente, en espera sin host y sin ocupar lugar.
  Un cron cada 5 min le da el turno al pedido más viejo, le pregunta a
  upgrade.odoo.com cómo va el que está allá y libera el build de bajada cuando
  termina. El turno se libera al bajar la base. Si los de adelante no entran en
  una hora, el pedido corta apenas llega; si pasa una hora en la fila, también.
  Un relanzamiento del build de bajada con la base ya bajada la reusa sin
  pedírsela de nuevo a Odoo.

  El aviso de ``notify-nightly-ko`` usa el webhook del parámetro de sistema
  ``runbot_upgrade.nightly_ko_webhook``; sin él, no avisa.

Créditos
========

**Adhoc SA** - www.adhoc.com.ar
