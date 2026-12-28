# Migración de `sap_integration` a ERPNext 16

`version-16` parte de la rama remota e incorpora los flujos de `develop` hasta `abc48fc`. Se conservaron los mapeos que administra cada sitio. La rama remota tenía marcadores de conflicto en código y fixtures que impedían cargar varios módulos.

## Hallazgos y cambios

| Área | Riesgo al pasar a v16 | Cambio inicial |
| --- | --- | --- |
| Instalación y navegación | El `Workspace` requiere `type`. La navegación usa `/desk`. Los reportes estándar de v15 retirados del core quedaban huérfanos al migrar. | Se agregó `type: Workspace`, se registró el acceso de la app y el Workspace se sincroniza desde su definición estándar. |
| Órdenes de venta hacia SAP | Frappe deshabilita `frappe.db.commit()` dentro de `on_submit`. Si el envío externo se confirma y la transacción local falla, un reintento puede duplicar la orden cuando la validación de duplicados está desactivada. | La referencia de SAP y la bitácora quedan en la transacción del documento. La sesión SAP se cierra al terminar. |
| Facturas y entregas | La declaración duplicada de `override_doctype_class` dejaba inactiva la excepción de fecha de vencimiento de facturas. ERPNext v16 centraliza la validación de lotes, incluso en paquetes `Serial and Batch Bundle`. | Facturas y entregas usan `extend_doctype_class`. La entrega importada admite lotes vencidos y conserva la validación de lotes deshabilitados. |
| Fabricación e inventario | El job WMS reemplazaba un método interno de `Stock Entry` al importar el módulo. Además, Frappe cambió el orden implícito de varias consultas de `modified` a `creation`. | `Stock Entry` usa una extensión registrada por Frappe y conserva la validación estándar para entradas sin referencia SAP. Se fijó el orden previo en la selección de BOM alternativo y de transferencias para consumo. |
| Fixtures | Los reportes y formatos del core se reimportaban desde copias de v15. Los `Property Setter` exportados modificaban permisos y formularios de otras apps. | Los fixtures del conector contienen 56 campos propios, con anclajes que existen en ERPNext o en el mismo fixture. Las columnas de lista de SAP se conservaron en sus definiciones. Los reportes, formatos y `Property Setter` existentes quedan bajo control del sitio y de las apps que los administran. |
| Instalación sin configurar SAP | Una orden de venta local podía consultar la configuración SAP antes de verificar el usuario. El consumo de fabricación se aplicaba incluso a órdenes de trabajo locales. | Las órdenes solo envían datos a SAP cuando el usuario y la compañía están configurados. El consumo proporcional de SAP se limita a órdenes de trabajo con referencia SAP. |
| Dependencias | El flujo de CI seguía usando Python 3.10, Node 18 y MariaDB 10.6. | CI instala Frappe y ERPNext `version-16` con Python 3.14, Node 24 y MariaDB 11.8. |

## Pruebas iniciales de la migración

- `bench get-app` desde la rama local, instalación limpia y `bench migrate` con Frappe 16.66.0, ERPNext 16.63.0 y Python 3.14. Se verificaron 56 campos y el acceso desde el Workspace. Los 13 jobs registrados se ejecutaron con el sitio sin configurar y sin solicitudes externas.
- Instalación y `bench migrate` en un sitio aislado con POS Awesome, FEL Integration EDX, Edinova y Control de Entregas registrados. La instalación de SAP no modificó los 205 reportes, 72 formatos de impresión y 193 `Property Setter` que estaban en ese sitio antes de instalar.
- Se validaron dos órdenes de venta de prueba con SAP sin configurar, incluida una orden de un usuario autorizado cuya compañía aún no figuraba en el mapeo.
- El sitio sintético migrado desde Frappe 15.101.4 y ERPNext 15.100.0 conservó credenciales ficticias, mapeos y el cursor de sincronización incremental tras aplicar estos cambios.
- Pasaron 19 pruebas automatizadas. El ensayo local usó MariaDB 10.11. CI usa MariaDB 11.8.

El conector usa los assets existentes del bench. En el bench aislado, la compilación general de páginas de Frappe reportó una dependencia `@framework/ui/island` sin resolver. La instalación del conector pasó con `--skip-assets`.

La instalación inicial de `procode_control_entregas` desde su rama `version-15` mostró un error de Workspace por falta de `type`. Ese fallo pertenece a Control de Entregas. Con esa app ya registrada, se completaron la instalación de SAP y la migración del sitio aislado.

## Integración de los cambios recientes de `develop`

Se incorporaron las entradas de compras, las devoluciones de producción y los ajustes de inventario, transferencias, emisiones y clientes. Compras agrega cinco campos, el acceso desde el Workspace y la barra lateral, y un job cada hora. El tipo `Return of Production` se crea durante la instalación o migración si falta, con propósito `Material Receipt`.

Las entradas de compras usan la validación estándar de ERPNext para completar los datos de artículos y calcular impuestos. El precio se toma con o sin IVA según la plantilla. El movimiento de una devolución y la actualización del consumo se confirman juntos. Si falla una lectura de inventario, se revierten los cambios de la conciliación antes de calcular sobrantes.

En un sitio aislado con Frappe 16.66 y ERPNext 16.63 se verificaron la instalación, los 61 campos, los 14 jobs sin conexión a SAP y 21 pruebas automatizadas. Con datos simulados se probaron una entrada de compras con IVA y lote, la conciliación de entradas y salidas con y sin lote, la actualización de vencimiento sin volver a aplazarlo en un reintento y una devolución de producción con rollback y reintento sin duplicados.

## Validación en una copia del sitio

- Comparar los `DocEntry` y `DocNum`, los mapeos por compañía, las credenciales, la lista de almacenes y los cursores de `Delta Load Transaccionales` antes y después de migrar. Mantener suspendido el scheduler durante la primera comparación.
- Probar con SAP de pruebas una orden ERPNext → SAP y su reintento, además de una orden, una entrega, una factura y sus cancelaciones SAP → ERPNext. Comparar importes, impuestos, enlaces entre documentos y referencias FEL. ERPNext v16 cambió el detalle de impuestos por ítem de JSON a una tabla hija. Revisar los formatos personalizados del sitio que usen el campo anterior.
- Conciliar saldo y valoración por artículo, almacén y lote. Incluir un lote vencido, uno deshabilitado, una transferencia con el mismo artículo en dos líneas, un recibo parcial de fabricación y el consumo asociado.

Fuentes oficiales. [Migración de Frappe v16](https://github.com/frappe/frappe/wiki/Migrating-to-version-16), [migración de ERPNext v16](https://github.com/frappe/erpnext/wiki/Migration-Guide-To-ERPNext-Version-16) y [requisitos de instalación](https://docs.frappe.io/framework/user/en/installation).
