# Enchufado

Integración para Home Assistant que muestra el consumo eléctrico y su coste PVPC usando **Datadis** como fuente de datos, compatible con **e-distribución** y otras distribuidoras españolas.

Los precios PVPC se obtienen de la API pública de [ESIOS/REE](https://api.esios.ree.es/).

## Créditos

La lógica de estadísticas y persistencia de datos está derivada de [pvpc_energy](https://github.com/yinyang17/pvpc_energy) de [@yinyang17](https://github.com/yinyang17), usada bajo licencia MIT.

### Relación con pvpc_energy

Enchufado comparte con pvpc_energy la arquitectura, los IDs de estadísticas y la persistencia en CSV, pero obtiene el consumo desde **Datadis** en lugar de UFD. Datadis cubre las distribuidoras eléctricas de toda España, mientras que pvpc_energy está limitado a UFD — esa es la diferencia práctica entre ambas integraciones a la hora de elegir una u otra.

## ¿Qué hace?

- Descarga el consumo horario desde **Datadis** (compatible con e-distribución y otras distribuidoras)
- Descarga los precios horarios **PVPC** desde ESIOS/REE
- Crea estadísticas en el **panel de energía** de Home Assistant: consumo (kWh) y coste (€)
- Simula facturas mensuales usando el comparador oficial de la CNMC y publica el resultado como estado `enchufado.current_bill`
- Se actualiza automáticamente cada día a las 6:30 (con una ventana aleatoria de hasta 60 minutos para no cargar la API a la hora exacta)

## Requisitos

- Cuenta en [datadis.es](https://datadis.es) (gratuita)
- Token personal de la API de [ESIOS/REE](https://api.esios.ree.es/) (gratuito, se solicita por email)
- Home Assistant 2025.11 o superior

## Instalación vía HACS

1. Añade este repositorio como repositorio personalizado en HACS (categoría: Integración)
2. Instala **Enchufado**
3. Reinicia Home Assistant
4. Ve a **Ajustes → Dispositivos y servicios → Añadir integración → Enchufado**

## Configuración

El proceso de configuración tiene dos pasos:

**Paso 1 — Credenciales Datadis:**

| Campo | Descripción |
|-------|-------------|
| Usuario | Tu NIF/NIE (el mismo que usas en datadis.es) |
| Contraseña | Tu contraseña de datadis.es |
| NIF autorizado | Opcional, si el CUPS está a nombre de otra persona |
| Token API ESIOS-REE | Tu token personal de la API de ESIOS/REE, necesario para el precio PVPC |

**Paso 2 — Selección de suministro:**

Se muestran los suministros encontrados en tu cuenta. Al seleccionar uno, la potencia contratada y el código postal se obtienen automáticamente desde Datadis.

### Cambiar credenciales más adelante

No hace falta eliminar la integración: ve a **Ajustes → Dispositivos y servicios → Enchufado**, pulsa el icono del engranaje (**Configurar**) y vuelve a introducir tus credenciales de Datadis o el token de ESIOS-REE. Deja un campo vacío para conservar su valor actual; al guardar, la entrada se recarga automáticamente.

La interfaz de configuración está disponible en español e inglés.

## Entidades creadas

| Entidad | Tipo | Descripción |
|---------|------|-------------|
| `number.enchufado_facturas_a_mostrar` | Slider (1–24) | Número de facturas que se incluyen en `enchufado.current_bill` |
| `sensor.enchufado_precio_pvpc` | Sensor (`€/kWh`) | Precio PVPC en vivo (ESIOS/REE, 0 llamadas a Datadis) + curva de hoy y mañana |
| `sensor.enchufado_tramo_tarifario` | Enum (`p1`/`p2`/`p3`) | Tramo 2.0TD actual (Punta / Llano / Valle, incluye fines de semana y festivos nacionales) |
| `sensor.enchufado_precio_pvpc_mas_barato` | Sensor (`€/kWh`) | Próxima hora más barata y mejores ventanas contiguas de 2 h / 3 h |
| `sensor.enchufado_factura_actual` | Sensor (`€`) | Última factura simulada CNMC (numérica) + desglose y variación mensual |
| `sensor.enchufado_proyeccion_factura_fin_de_mes` | Sensor (`€`) | Proyección estimada al cierre del mes según ritmo diario |
| `sensor.enchufado_consumo_mensual` | Sensor (`kWh`) | Consumo del mes en curso + reparto Punta / Llano / Valle y precio medio |
| `sensor.enchufado_consumo_en_valle` | Sensor (`%`) | Porcentaje del consumo mensual realizado en tramo Valle (P3) |
| `sensor.enchufado_ultimo_dato_datadis` | Diagnóstico (`date`) | Último día con datos de Datadis, lag y estado de cuota |
| `button.enchufado_actualizar_precios_pvpc` | Botón | Refresca precios PVPC de hoy/mañana desde ESIOS/REE (sin tocar cuota Datadis) |
| `button.enchufado_importar_datos_de_energia` | Botón | Lanza una importación normal respetando el cooldown y la cuota de Datadis |
| `button.enchufado_reprocesar_estadisticas` | Botón | Regenera estadísticas locales desde los CSV sin llamadas a red |

## Panel de visualización

Se incluye un panel listo para importar en `dashboards/enchufado.yaml` (layout moderno `sections` con precio PVPC en vivo, ventanas baratas, curva 48 h en ApexCharts, proyección de factura, reparto Punta/Llano/Valle y controles).

## Protección de cuota Datadis

- **Fail-fast en 429:** ante un `429` sin `Retry-After` detiene al instante (0 reintentos) y bloquea hasta medianoche peninsular; con `Retry-After` reintenta como máximo 1 vez.
- **Caché de token y cooldown de 12 h:** reutiliza el JWT entre reinicios (archivo `0600`) y evita repetir peticiones de consumo en reinicios/recargas cuando ya se consultó en las últimas 12 horas.
- **Ventana de gracia de 7 días:** una hora faltante antigua nunca trunca meses de histórico ni fuerza descargas completas repetidas.

## Estadísticas del panel de energía

Ve a **Ajustes → Panel de energía** y añade:

- `enchufado:consumption` — Consumo en kWh
- `enchufado:cost` — Coste en €

## Simulación de facturas

La entidad `enchufado.current_bill` contiene el importe de la última factura simulada y un atributo `bills` con el desglose de las N facturas más recientes (N se controla con el slider `Facturas a mostrar`).

Cada factura incluye: importe total, coste de potencia, coste de energía, alquiler de contador e IVA.

> **Nota de privacidad:** la simulación envía a comparador.cnmc.gob.es la curva horaria completa de consumo (incluyendo el CUPS) para los períodos facturados. No se envía ningún otro dato personal.

## Servicios disponibles

| Servicio | Descripción |
|----------|-------------|
| `enchufado.import_energy_data` | Importa datos nuevos desde Datadis/ESIOS |
| `enchufado.force_import_energy_data` | Fuerza reimportación completa ignorando caché |
| `enchufado.reprocess_energy_data` | Regenera estadísticas desde datos locales |

## Licencia

MIT
