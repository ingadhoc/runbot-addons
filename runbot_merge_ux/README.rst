===========
Mergebot UX
===========

Personalizaciones de Adhoc sobre la mergebot (``runbot_merge``).

Características
===============

- **Página de forward-ports pendientes para usuarios internos**: un usuario
  interno sin el grupo *Mergebot Administrator* puede abrir
  ``/forwardport/outstanding``. La página lee los batches de los PRs
  (``runbot_merge.batch``), y el módulo da permiso de solo lectura sobre ese
  modelo a los usuarios internos. Escribir, crear y borrar batches sigue siendo
  del administrador.
