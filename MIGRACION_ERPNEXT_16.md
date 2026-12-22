# Migración de `sap_integration` a ERPNext 16

`version-16` parte de la rama remota e incorpora los flujos de `develop` hasta `f7cf43d`. Se conservaron los mapeos que administra cada sitio. La rama remota tenía marcadores de conflicto en código y fixtures que impedían cargar varios módulos.

## Hallazgos y cambios

| Área | Riesgo al pasar a v16 | Cambio inicial |
| --- | --- | --- |
| Instalación y navegación | El `Workspace` requiere `type`. La navegación usa `/desk`. Los reportes estándar de v15 retirados del core quedaban huérfanos al migrar. | Se agregó `type: Workspace`, se registró el acceso de la app y se retiraron seis reportes antiguos del fixture. |
| Órdenes de venta hacia SAP | Frappe deshabilita `frappe.db.commit()` dentro de `on_submit`. Si el envío externo se confirma y la transacción local falla, un reintento puede duplicar la orden cuando la validación de duplicados está desactivada. | La referencia de SAP y la bitácora quedan en la transacción del documento. La sesión SAP se cierra al terminar. |
| Facturas y entregas | La declaración duplicada de `override_doctype_class` dejaba inactiva la excepción de fecha de vencimiento de facturas. ERPNext v16 centraliza la validación de lotes, incluso en paquetes `Serial and Batch Bundle`. | Facturas y entregas usan `extend_doctype_class`. La entrega importada admite lotes vencidos y conserva la validación de lotes deshabilitados. |
| Fabricación e inventario | El job WMS reemplazaba un método interno de `Stock Entry` al importar el módulo. Además, Frappe cambió el orden implícito de varias consultas de `modified` a `creation`. | `Stock Entry` usa una extensión registrada por Frappe y conserva la validación estándar para entradas sin referencia SAP. Se fijó el orden previo en la selección de BOM alternativo y de transferencias para consumo. |
| Dependencias | El flujo de CI seguía usando Python 3.10, Node 18 y MariaDB 10.6. | CI instala Frappe y ERPNext `version-16` con Python 3.14, Node 24 y MariaDB 11.8. |

## Pruebas realizadas

- Instalación y `migrate` en un sitio limpio con Frappe 16.66.0, ERPNext 16.63.0 y Python 3.14. Se verificó la carga de 55 campos personalizados, el registro de 13 jobs y el acceso a SAP Integration desde el escritorio.
- Migración de un sitio sintético de Frappe 15.101.4 y ERPNext 15.100.0 a v16. Se conservaron la configuración SAP por compañía, el mapeo de órdenes y el cursor de sincronización incremental.
- Pasaron 14 pruebas automatizadas. El ensayo local usó MariaDB 10.11. La configuración de CI usa MariaDB 11.8.

## Validación en una copia del sitio

- Comparar los `DocEntry` y `DocNum`, los mapeos por compañía, las credenciales, la lista de almacenes y los cursores de `Delta Load Transaccionales` antes y después de migrar. Mantener suspendido el scheduler durante la primera comparación.
- Probar con SAP de pruebas una orden ERPNext → SAP y su reintento, además de una orden, una entrega, una factura y sus cancelaciones SAP → ERPNext. Comparar importes, impuestos, enlaces entre documentos y referencias FEL. ERPNext v16 cambió el detalle de impuestos por ítem de JSON a una tabla hija. Hay formatos de impresión exportados que todavía mencionan el campo anterior.
- Conciliar saldo y valoración por artículo, almacén y lote. Incluir un lote vencido, uno deshabilitado, una transferencia con el mismo artículo en dos líneas, un recibo parcial de fabricación y el consumo asociado.
- Revisar los 454 `Property Setter` y los reportes estándar que siguen exportados en esta app. La migración puede sobrescribir configuraciones de permisos y presentación de otras apps. Se detectaron seis campos personalizados cuyos anclajes dependen de personalizaciones externas a Frappe y ERPNext.

Fuentes oficiales. [Migración de Frappe v16](https://github.com/frappe/frappe/wiki/Migrating-to-version-16), [migración de ERPNext v16](https://github.com/frappe/erpnext/wiki/Migration-Guide-To-ERPNext-Version-16) y [requisitos de instalación](https://docs.frappe.io/framework/user/en/installation).
