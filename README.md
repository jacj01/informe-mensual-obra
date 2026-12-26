<div align="center">

<img src="Logo.png" alt="Logo Informe Mensual de Obra" width="92" />

# Informe Mensual de Obra

**Sistema de Gestión Técnica y Financiera para Obras Públicas por Administración Directa (Perú)**

<!-- VERSION_BADGE -->**Versión actual:** `v1.4.3`<!-- /VERSION_BADGE -->

[![Última Release](https://img.shields.io/github/v/release/jacj01/informe-mensual-obra?label=%C3%9Altima%20Release&color=1b3a6b&style=for-the-badge)](https://github.com/jacj01/informe-mensual-obra/releases/latest)
[![CI/CD Build & Release](https://img.shields.io/github/actions/workflow/status/jacj01/informe-mensual-obra/release.yml?label=CI%2FCD%20Release&style=for-the-badge)](https://github.com/jacj01/informe-mensual-obra/actions/workflows/release.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-SQLAlchemy-000000?style=for-the-badge&logo=flask&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-Multi--Tenant-003B57?style=for-the-badge&logo=sqlite&logoColor=white)

</div>

---

## Vista Previa del Aplicativo

| Inicio de Sesión Interactivo | Panel Principal (Resumen Financiero) |
| :---: | :---: |
| <img src="docs/img/01_login.png" alt="Login Interactivo" width="100%" /> | <img src="docs/img/02_dashboard.png" alt="Resumen Financiero" width="100%" /> |
| **Almacén de Obra (FE-07 Movimiento Diario)** | **Control de Licencias y Portabilidad** |
| <img src="docs/img/03_almacen_fe07.png" alt="FE-07 Movimiento Diario" width="100%" /> | <img src="docs/img/04_licencias.png" alt="Licencias por Usuario" width="100%" /> |

---

## Flujo Operativo y Arquitectura

```mermaid
flowchart LR
    A["1. Cabecera y Presupuesto (SIAF 2.6.2.3)"] --> B["2. Órdenes O/C y O/S + Manifiesto"]
    B --> C["3. Almacén (FE-07, FE-08, Kardex)"]
    B --> D["4. Tareo y Planilla (CAPECO / D.L. 728)"]
    C --> E["5. Caja Chica y Reportes A4 / Excel"]
    D --> E
    E --> F["6. Liquidación y Anexos 07–19 (Dir. 017-2023-CG)"]
```

```mermaid
flowchart TD
    S["Super Usuario (Control Central)"] --> M[("Base Maestra\ninstance/informe.db")]
    M --> L["Licencias HMAC-SHA256\nvinculadas a UUID"]
    M --> P["Portabilidad .lic\n(Credenciales + UUID + BD)"]
    M --> T1[("Tenant Admin 1\nadmin_1/informe.db")]
    M --> T2[("Tenant Admin N\nadmin_N/informe.db")]
    P -.-> R["Respaldo independiente\nrespaldos_soporte/"]
```

---

## Módulos y Funcionalidades (Desplegable)

<details>
<summary><b>1. Panel Principal y Control Presupuestal</b> — KPIs, gráficos y alerta fija de Saldo PIM</summary>

- KPIs en tiempo real: **PIM**, **Ejecutado en el período**, **Saldo disponible** y **Presupuesto según Expediente Técnico**.
- **Semáforo y alerta fija de Saldo PIM:** Permanece visible en el panel cuando el saldo es inferior al 10% (`Por agotarse`), llega a `S/ 0.00` (`Agotado`) o es negativo.
- Gráficos interactivos de ejecución mensual y participación por componente.

</details>

<details>
<summary><b>2. Cabecera, Presupuesto y Manifiesto de Gastos (FE-05 / FE-06)</b></summary>

- Datos generales del proyecto (Entidad, Unidad Ejecutora, CUI, Meta, ubicación, escudo institucional y responsables técnicos).
- Registro de **Órdenes de Compra (`O/C`)** y **Órdenes de Servicio (`O/S`)** con desagregado de insumos, estado devengado y número SIAF.
- Generación de **FE-05**, **FE-06** y **Manifiesto de Gastos** para impresión A4 y exportación a Excel.

</details>

<details>
<summary><b>3. Almacén de Obra (FE-07, FE-08, Kardex e Inventario)</b></summary>

- **FE-07 Movimiento Diario:** Agrupación unificada por insumo (sin duplicados por mayúsculas/espacios), ordenamiento alfabético `A–Z`, saldo corrido y buscador instantáneo.
- **Controles de integridad:**
  - Fecha actual por defecto en Entrada y Salida.
  - Alerta y bloqueo automático si se ingresa una fecha menor a la última salida registrada del material.
  - Unidad de medida bloqueada; **Precio unitario (S/)** editable en Entrada y bloqueado en Salida (hasta **6 decimales**).
- **FE-08 Almacén Valorizado, Kardex por material, Informe de Inventario y Acta de Entrega**, además de importación directa desde O/C.

</details>

<details>
<summary><b>4. Tareo, Planilla de Personal y Caja Chica</b></summary>

- Control diario de asistencia (días laborados, domingos y feriados) para personal **Obrero** (CAPECO / R.M. N° 197-2025-TR) y **Técnico** (D.L. 728).
- Cálculo automático de planilla y devengado directo (`PLLA`) en el manifiesto.
- Control de fondo fijo y rendiciones de **Caja Chica**.

</details>

<details>
<summary><b>5. Liquidación Técnica-Financiera, Anexos 07–19 e Informe Final</b></summary>

- Memoria descriptiva, actividades ejecutadas y evaluación técnica-financiera según **Directiva N° 017-2023-CG/GMPL**.
- **Anexos N° 07 al 19** listos para impresión en formato A4 calibrado.
- **Informe Final (Anexo N° 02):** Lista interactiva de 20 documentos con auto-guardado AJAX y sincronización automática al imprimir.

</details>

<details>
<summary><b>6. Multi-Tenant, Licencias por UUID, Portabilidad (.lic) y Auto-Update</b></summary>

- **Aislamiento Multi-Tenant:** Cada Administrador posee su propia base SQLite independiente (`instance/datos/admin_<id>/informe.db`).
- **Licencias vinculadas por UUID:** Códigos alfanuméricos de un solo uso estricto ligados al usuario y al **UUID del computador autorizado**.
- **Portabilidad de Usuarios (`.lic`):** Exporta e importa de forma cifrada credenciales, UUID del equipo, licencia y una copia de respaldo independiente de la BD para soporte técnico sin alterar bases existentes.
- **CI/CD y Auto-Update:** Cada versión publicada genera automáticamente el instalador `.exe`, el paquete `.zip`, su checksum `.sha256` y actualiza este `README.md`.

</details>

---

## Instalación y Ejecución Local

<details>
<summary><b>Ver comandos de instalación y arranque en Windows</b></summary>

1. Instalar dependencias:
   ```powershell
   pip install -r informe_web/requirements.txt
   ```
2. Iniciar el servidor local:
   - **Sin consola (segundo plano):** doble clic en `iniciar_sin_consola.vbs`
   - **Con consola:** ejecutar `iniciar_local.bat` o:
     ```powershell
     python informe_web/servidor_silencioso.py
     ```
3. Acceder desde el navegador: `http://127.0.0.1:5000`

</details>

---

## Créditos

Elaborado y diseñado por **INGENIERIA DE LA CONSTRUCCION PROYECTOS Y ASESORIA S.A.C. (INGCPA S.A.C.)**  
RUC: `20603860935` · Correo: `ingcpa.sac@gmail.com`
