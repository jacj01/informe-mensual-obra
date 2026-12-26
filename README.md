# Informe Mensual de Obra (v1.4.3)

Sistema integral de gestión técnica y financiera para **obras públicas por Administración Directa** en el Perú. Diseñado para el control presupuestal, manifiesto de gastos, almacén valorizado, tareo de personal, liquidación técnica-financiera y emisión de formatos oficiales listos para impresión en A4 y exportación a Excel.

---

## Marco Normativo Aplicable

- **Clasificadores de Gasto SIAF** (genérica `2.6.2.3` y clasificadores configurables).
- **Régimen de Construcción Civil (CAPECO / R.M. N° 197-2025-TR)** y **D.L. 728**.
- **Directiva N° 017-2023-CG/GMPL** de la Contraloría General de la República (Anexos N° 07 al 19).

---

## Módulos y Funcionalidades Principales

### 1. Panel Principal (Resumen Financiero)
- Indicadores clave (KPIs): Presupuesto Institucional Modificado (PIM), Ejecutado en el período, Saldo por ejecutar y Presupuesto según Expediente Técnico.
- **Semáforo y alerta fija de Saldo PIM:** Avisa de forma permanente cuando el saldo está por agotarse (`<= 10%`), llega a `S/ 0.00` (agotado) o pasa a negativo.
- Gráficos de ejecución presupuestal mensual y participación por componente.

### 2. Cabecera y Configuración Presupuestal
- Registro de datos generales del proyecto: Entidad, Unidad Ejecutora, CUI, Meta, ubicación geográfica, logotipo/escudo institucional y responsables (Residente, Supervisor, Administrador y Almacenero).
- Configuración de clasificadores presupuestales, componentes (`Costo Directo`, `Gastos Generales`, `Gastos de Supervisión`, `Elaboración de Expediente Técnico`, `Liquidación de Obra`) y adicionales.

### 3. Órdenes (O/C, O/S) y Manifiesto de Gastos
- Registro de Órdenes de Compra (`O/C`) y Órdenes de Servicio (`O/S`) con desagregado de insumos y servicios.
- Control de estado devengado, número SIAF, proveedor y vinculación directa con almacén.
- Reportes imprimibles en A4 y exportación a Excel (**FE-05**, **FE-06** y **Manifiesto de Gastos**).

### 4. Almacén de Obra (FE-07, FE-08, Kardex e Inventario)
- **FE-07 Movimiento Diario:** Tarjetas ordenadas alfabéticamente (`A–Z`) por material con agrupación unificada (sin duplicados por mayúsculas o espacios), saldo corrido, búsqueda en tiempo real e impresión individual o mensual.
- **Validaciones operativas en Almacén:**
  - Fecha actual por defecto tanto en **Entrada** como en **Salida**.
  - Bloqueo y alerta inmediata si se intenta registrar una entrada o salida con fecha anterior a la última salida registrada del material.
  - Unidad de medida bloqueada; **Precio unitario (S/)** editable en Entrada y bloqueado en Salida, con soporte de hasta **6 decimales**.
- **FE-08 Almacén Valorizado, Kardex por material, Informe de Inventario y Acta de Entrega:** Saldos físicos y valorizados con ajuste automático a `0.00` para remanentes mínimos (`<= 0.0001`).
- Importación directa de materiales desde una Orden de Compra (`Agregar por O/C`).

### 5. Tareo y Planilla de Personal
- Control diario de asistencia (días laborados, domingos y feriados) para personal **Obrero** y **Técnico**.
- Cálculo automático de remuneraciones, descuentos de ley y generación de gasto `PLLA` (devengado) en el manifiesto.

### 6. Caja Chica (Rendiciones)
- Control del fondo fijo asignado, registro de rendiciones y cálculo de saldo corrido.

### 7. Liquidación Técnica-Financiera, Anexos e Informe Final
- Gestión de actividades ejecutadas, memoria descriptiva y evaluación técnica-financiera.
- **Anexos 07 al 19** de la Directiva N° 017-2023-CG/GMPL.
- **Informe Final de Obra (Anexo N° 02):** Relación interactiva de los 20 documentos adjuntos con auto-guardado en tiempo real y vista de impresión sincronizada.

### 8. Seguridad, Multi-Tenant, Licencias y Portabilidad
- **Arquitectura Multi-Tenant SQLite:**
  - **Base Maestra (`instance/informe.db`):** Cuentas de **Super Usuario** y usuarios globales, suscripción y licencias criptográficas HMAC-SHA256.
  - **Base por Administrador (`instance/datos/admin_<id>/informe.db`):** Datos aislados de cada proyecto y sus operadores.
- **Inicio de Sesión y Seguridad:** Protección CSRF, límite de intentos de ingreso, cierre automático de sesión por inactividad (15 minutos), cabeceras de seguridad HTTP y diseño UX/UI interactivo.
- **Control de Licencias por UUID:** Generación de códigos de activación de un solo uso vinculados al usuario y al **UUID del computador autorizado**.
- **Portabilidad de Usuarios (`.lic`):** Exportación e importación cifrada que incluye credenciales, UUID del equipo, estado de licencia y una copia independiente de la base de datos para respaldo de soporte sin alterar bases existentes.

### 9. Respaldo de Datos y Actualizaciones Automáticas
- Respaldos cifrados locales con verificación de integridad y restauración segura.
- Compilación y publicación automatizada en **GitHub Releases** (instalador `.exe` y paquete de actualización `.zip` con checksum `.sha256`).

---

## Arquitectura y Stack Tecnológico

- **Backend:** Python 3, Flask, SQLAlchemy (SQLite en modo WAL), Waitress.
- **Frontend:** Jinja2, CSS3 (`style.css`, `print.css`), JavaScript Vanilla, Bootstrap Icons.
- **Exportación:** OpenPyXL (Excel) y hojas de impresión HTML/CSS calibradas para formato A4.

---

## Ejecución en Entorno Local (Windows)

1. Clonar el repositorio e instalar dependencias:
   ```powershell
   pip install -r informe_web/requirements.txt
   ```
2. Iniciar el servidor local:
   - En segundo plano (sin consola): ejecutar `iniciar_sin_consola.vbs`
   - Con consola visible: ejecutar `iniciar_local.bat` o:
     ```powershell
     python informe_web/servidor_silencioso.py
     ```
3. Abrir en el navegador: `http://127.0.0.1:5000`

---

## Créditos

Elaborado y diseñado por **INGENIERIA DE LA CONSTRUCCION PROYECTOS Y ASESORIA S.A.C. (INGCPA S.A.C.)**  
RUC: `20603860935` · Correo: `ingcpa.sac@gmail.com`
