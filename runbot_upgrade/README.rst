==============
Runbot Upgrade
==============

Herramientas del pipeline de actualización de versión en runbot. De a poco va a
reunir lo que hoy vive como código de steps en la configuración de runbot.

Características
===============

- **Base migrada en un release de GitHub**: ``build._upload_dump_to_release(repo, tag)``
  sube el ``logs/<dest>-upgraded.zip`` del build al release ``tag`` del repo
  (``owner/name``), lo crea si no existe y borra los assets de builds anteriores.
  Usa el token del remote de ese repo en runbot, que nunca va al log. Se llama
  desde el código python de un step::

      build._upload_dump_to_release('ingadhoc/odoo-upgrade', 'base-20.0')

  Si GitHub rechaza la subida, lo anota en el log del build como ``INFO`` y
  devuelve ``False``: no cambia el resultado del build, porque un ``WARNING`` lo
  pasaría a *warn* y la Fase B solo toma builds verdes. Si el token no puede
  escribir en el repo, el mensaje lo dice. Si la subida anda pero no se pueden
  borrar los assets anteriores, también lo anota y devuelve ``True``.

Créditos
========

**Adhoc SA** - www.adhoc.com.ar
