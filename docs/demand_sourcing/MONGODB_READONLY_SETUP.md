# Credencial MongoDB de lectura para el buscador local

La sincronización automática del buscador consulta únicamente `URLS.universo_cartera_prop360`. El proceso ejecuta `ping`, `connectionStatus`, `count_documents` y `find` con una proyección permitida. No lee conversaciones, leads, contactos, seguimientos ni gestiones comerciales. La verificación de permisos rechaza cualquier acceso a otras bases o colecciones y cualquier acción distinta de `find`.

## 1. Crear un rol personalizado de colección

En MongoDB Atlas:

1. Abre el proyecto y entra en **Security → Database & Network Access → Custom Roles**.
2. Selecciona **Add New Custom Role**.
3. Usa el nombre `procasaSearchCatalogReader`.
4. No heredes otros roles.
5. En **Collection Actions**, agrega solamente `find`.
6. Configura **Database** como `URLS` y **Collection** como `universo_cartera_prop360`.
7. Guarda el rol.

No selecciones `read` a nivel de base de datos: da acceso a todas las colecciones de esa base y el buscador solo necesita `find` sobre la colección anterior.

## 2. Crear el usuario de base de datos

1. En **Security → Database & Network Access → Database Users**, selecciona **Add New Database User**.
2. Elige autenticación por contraseña y un usuario dedicado, por ejemplo `procasa_search_reader`.
3. Asigna únicamente el rol personalizado `procasaSearchCatalogReader`. No combines roles integrados, privilegios específicos adicionales ni roles de administración.
4. Si Atlas permite restringir el usuario a clústeres, selecciona solo el clúster que contiene `URLS`.
5. Genera una contraseña única, guárdala en el gestor corporativo de contraseñas y no la compartas en chat, Git o archivos de exportación.

## 3. Restringir el acceso de red

En **Security → Network Access**, permite la IP pública actual de este computador con máscara `/32`. No uses `0.0.0.0/0`. Si la IP cambia, actualiza la regla desde Atlas.

## 4. Configurar el URI en Windows

En Atlas, abre **Connect → Drivers** para copiar el host SRV del clúster. En Windows, busca **Editar las variables de entorno de la cuenta** y crea una variable de usuario:

- Nombre: `MONGODB_READONLY_URI`
- Valor: `mongodb+srv://procasa_search_reader:<CONTRASENA_URL_ENCODED>@<HOST_DEL_CLUSTER>/URLS?authSource=admin&retryWrites=false&w=majority&appName=ProcasaLocalReadonly`

Sustituye el host por el entregado por Atlas y la contraseña por la contraseña del usuario, codificando como URL los caracteres reservados. Conserva `authSource=admin` y la ruta de base `URLS`. La variable queda en el perfil local de Windows; no la guardes en el repositorio ni en `demand_config.json`.

Cierra todas las instancias del buscador y vuelve a abrirlo desde el acceso directo para que Windows entregue la variable al proceso. Si la URI falla, revisa host, contraseña codificada, `authSource`, IP permitida y el rol efectivo del usuario.

## 5. Sincronizar y comprobar

Desde PowerShell, en la raíz de este repositorio, ejecuta:

```powershell
& "C:\Users\pgall\Desktop\Python\.venvs\procasa-search-validation-20261126\Scripts\python.exe" `
  "scripts\sync_local_procasa_catalog.py" `
  --catalog "C:\Users\pgall\Desktop\Python\procasa-search-local-results-20261126\catalog_operativo.db" `
  --mongo
```

El sincronizador comprueba los privilegios efectivos antes de leer la colección. Solo escribe el resultado normalizado en el SQLite local. Si Atlas muestra un recurso más amplio que la colección indicada, o una acción además de `find`, aborta sin actualizar el catálogo.

El servidor informa el origen y la última sincronización en `/api/status` y en el pie de la interfaz. Si `catalog_operativo.db` falta, no es íntegro o no es SQLite, el acceso directo muestra un error; nunca carga silenciosamente `catalog_desktop.json`.
