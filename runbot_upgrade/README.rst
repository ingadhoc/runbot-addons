==============
Runbot Upgrade
==============

Herramientas del pipeline de actualización de versión en runbot. De a poco va a
reunir lo que hoy vive como código de steps en la configuración de runbot.

Características
===============

- **Base migrada en un release de GitHub**: el step ``upload-dump-release``, que
  viene con el módulo, llama a ``build._upload_dump_to_release()``. En la Fase A
  de la nightly (sin padre) y con el build en verde, sube el
  ``logs/<dest>-upgraded.zip`` al release ``base-<versión destino>`` de
  ``ingadhoc/odoo-upgrade``, lo crea si no existe y borra los dumps de builds
  anteriores (``base-<versión>-<build>.zip``). Los demás archivos del release no
  se tocan. Usa el token del remote de ese repo en runbot, que nunca va al log.

  El step se agrega a mano a la config de la Fase A, después de
  ``normalize-upgraded-dump``.

  Si GitHub rechaza la subida, lo anota en el log del build como ``INFO`` y
  devuelve ``False``: no cambia el resultado del build, porque un ``WARNING`` lo
  pasaría a *warn* y la Fase B solo toma builds verdes. Si el token no puede
  escribir en el repo, el mensaje lo dice. Si la subida anda pero no se pueden
  borrar dumps anteriores, deja una línea que empieza con «Could not delete the
  earlier dumps», con cuántos quedaron, y devuelve ``True``.

Créditos
========

**Adhoc SA** - www.adhoc.com.ar
