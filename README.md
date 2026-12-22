### Sap Integration

conexion a sap

### Instalación en ERPNext 16

Usa la rama `version-16` en un bench que ya tenga Frappe y ERPNext 16. Reemplaza `sitio.localhost` por el nombre del sitio de destino.

```bash
cd /ruta/al/bench-v16
bench get-app --branch version-16 --skip-assets https://github.com/MaynorVasquez/sap_integration
bench --site sitio.localhost install-app sap_integration
bench --site sitio.localhost list-apps
```

Si la rama corregida está en una copia local, usa su ruta en el primer comando de Bench.

```bash
bench get-app --soft-link --skip-assets sap_integration /ruta/a/la/copia-version-16
```

`--skip-assets` reutiliza los assets del bench. Los formularios de SAP Integration usan los scripts estándar de DocType que carga Frappe. Después de instalar, configura `SAP Credentials`, los mapeos por compañía y las autorizaciones desde el Workspace **SAP Integration**.

Consulta las pruebas y los escenarios pendientes en [Migración a ERPNext 16](MIGRACION_ERPNEXT_16.md).

### Actualización 15.6.15

Para desplegar, configurar y revertir la actualización de forma controlada,
consulta [README_ACTUALIZACION_15.6.15.md](README_ACTUALIZACION_15.6.15.md).

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/sap_integration
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### CI

This app can use GitHub Actions for CI. The following workflows are configured:

- CI: Installs this app and runs the installation and regression tests for `version-16`.
- Linters: Runs [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.


### License

mit
