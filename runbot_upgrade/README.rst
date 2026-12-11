==============
Runbot Upgrade
==============

Herramientas del pipeline de actualización de versión en runbot. De a poco va a
reunir lo que hoy vive como código de steps en la configuración de runbot.

Características
===============

- **Base migrada en un release de GitHub**: el step ``upload-dump-release``, que
  viene con el módulo, sube la base migrada de la Fase A de la nightly al release
  ``base-<versión destino>`` de ``ingadhoc/odoo-upgrade`` y borra los dumps de
  builds anteriores. Se agrega a mano a la config de la Fase A, después de
  ``normalize-upgraded-dump``. Si algo falla, lo anota en el log del build sin
  cambiar su resultado.

Créditos
========

**Adhoc SA** - www.adhoc.com.ar
