"""Tests funcionales del frontend con Playwright (Chromium headless).

Comproran flujos reales de usuario contra un servidor Uvicorn arrancado
por los fixtures de ``tests/conftest.py`` (base SQLite temporal):

* portada, catálogo, filtros, búsqueda y ficha de producto,
* registro, login (válido e inválido) y cierre de sesión,
* carrito: añadir, cambiar cantidad y eliminar,
* checkout → pedido visible en el historial,
* página de cuenta y panel de administración,
* menú móvil responsive y ausencia de errores de JavaScript.

Cada test usa un **contexto de navegador aislado**: no arrastra sesión ni
carrito de pruebas anteriores.

Requisitos:  pip install playwright && python -m playwright install chromium
Ejecución:   python -m pytest tests/test_functional_ui.py -v
"""

from __future__ import annotations

import time
import uuid

import pytest

pytestmark = pytest.mark.ui

SLUG_OSO = "oso-vintage-serie-1950-30cm"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _esperar(condicion, *, timeout=10.0, mensaje="Condición no cumplida"):
    """Espera activa (el frontend trabaja con fetch + re-render)."""
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        if condicion():
            return
        time.sleep(0.2)
    raise AssertionError(mensaje)


def _email_nuevo() -> str:
    return f"ui-{uuid.uuid4().hex[:10]}@example.com"


def _registrar(page, servidor: str, nombre: str = "Usuario UI") -> str:
    """Crea una cuenta nueva y deja la sesión iniciada."""
    email = _email_nuevo()
    page.goto(f"{servidor}/registro.html", wait_until="networkidle")
    page.fill("#nombre", nombre)
    page.fill("#email", email)
    page.fill("#password", "clave12345")
    page.fill("#password2", "clave12345")
    page.click("#btn-crear")
    page.wait_for_url(f"{servidor}/", timeout=15_000)
    return email


def _login(page, servidor: str, email: str, password: str) -> None:
    page.goto(f"{servidor}/login.html", wait_until="networkidle")
    page.fill("#email", email)
    page.fill("#password", password)
    page.click("#btn-entrar")


def _anadir_primero_disponible(page, servidor: str) -> None:
    page.goto(f"{servidor}/tienda.html", wait_until="networkidle")
    page.locator(".producto-card .anadir-carrito:not([disabled])").first.click()
    _esperar(lambda: page.locator("#cart-badge").is_visible(),
             mensaje="El badge del carrito no apareció")


# --------------------------------------------------------------------------
# Catálogo
# --------------------------------------------------------------------------
def test_inicio_muestra_catalogo_y_secciones(page, servidor):
    page.goto(f"{servidor}/", wait_until="networkidle")

    assert page.locator(".hero h1").count() == 1, "falta el hero"
    assert page.locator(".cat-card").count() >= 6, "faltan categorías"
    assert page.locator("#destacados .producto-card").count() >= 1
    assert page.locator("#novedades .producto-card").count() >= 1
    assert page.locator("#ofertas .producto-card").count() >= 1
    assert page.locator("#search-form").count() == 1, "falta el buscador"
    assert page.locator(".footer-grid").count() == 1, "falta el pie"
    # Sin sesión y sin carrito, el contador no se muestra
    assert not page.locator("#cart-badge").is_visible()


def test_buscador_de_cabecera_lleva_a_la_tienda(page, servidor):
    page.goto(f"{servidor}/", wait_until="networkidle")
    page.fill("#search-form input[name=q]", "oso")
    page.click("#search-form button[type=submit]")
    page.wait_for_url("**/tienda.html?q=oso", timeout=10_000)
    page.wait_for_load_state("networkidle")
    assert page.locator(".producto-card").count() >= 1, "sin resultados para 'oso'"


def test_tienda_filtros_categoria_y_ordenacion(page, servidor):
    page.goto(f"{servidor}/tienda.html", wait_until="networkidle")
    total_inicial = page.locator(".producto-card").count()
    assert total_inicial >= 8, f"solo {total_inicial} productos en la tienda"

    # Filtro por categoría
    page.locator('#filtro-categorias input[value="kawaii"]').check()
    page.wait_for_url("**cat=kawaii**", timeout=10_000)
    _esperar(lambda: page.locator(".producto-card").count() >= 1,
             mensaje="el filtro 'kawaii' no dejó productos")

    # Ordenación por precio
    page.select_option("#ordenar", "price_asc")
    page.wait_for_url("**sort=price_asc**", timeout=10_000)
    # La rejilla se vacía y se repinta con el nuevo orden
    _esperar(lambda: page.locator(".producto-card").count() >= 1,
             mensaje="la ordenación no volvió a pintar productos")

    # Limpieza del filtro: vuelta al listado completo
    page.goto(f"{servidor}/tienda.html", wait_until="networkidle")
    assert page.locator(".producto-card").count() >= 8


def test_ficha_de_producto_muestra_detalles_y_resenas(page, servidor):
    page.goto(f"{servidor}/producto.html?slug={SLUG_OSO}", wait_until="networkidle")

    nombre = page.locator("#ficha-nombre").inner_text()
    assert nombre.startswith("Oso Vintage"), f"nombre inesperado: {nombre}"
    assert "€" in page.locator("#ficha-precio").inner_text()
    assert page.locator(".ficha-meta div").count() >= 4, "faltan metadatos"
    assert page.locator("#lista-resenas").count() == 1, "falta la sección de reseñas"


def test_pagina_inexistente_devuelve_404(page, servidor):
    respuesta = page.goto(f"{servidor}/pagina-que-no-existe.html")
    assert respuesta is not None and respuesta.status == 404


# --------------------------------------------------------------------------
# Autenticación
# --------------------------------------------------------------------------
def test_registro_de_usuario_nuevo(page, servidor):
    _registrar(page, servidor, nombre="Usuario Registro")

    # La cabecera refleja la sesión iniciada
    _esperar(lambda: "Usuario" in page.locator(".header-actions").inner_text(),
             mensaje="la cabecera no muestra el usuario registrado")
    assert page.locator("#btn-logout").is_visible()


def test_login_con_credenciales_invalidas_muestra_error(page, servidor):
    _login(page, servidor, "no-existe@peluchi.es", "clave-mala")
    page.wait_for_selector("#aviso .aviso", state="visible", timeout=10_000)

    aviso = page.locator("#aviso .aviso").inner_text().strip()
    assert aviso, "no se mostró ningún mensaje de error"
    assert "login.html" in page.url, "no permaneció en el login"
    # No se ha creado sesión
    assert page.locator("#btn-logout").count() == 0


def test_login_de_cliente_y_pagina_de_cuenta(page, servidor):
    _login(page, servidor, "cliente@peluchi.es", "cliente123")
    page.wait_for_url(f"{servidor}/", timeout=15_000)
    _esperar(lambda: "cliente" in page.locator(".header-actions").inner_text().lower(),
             mensaje="la cabecera no refleja el login del cliente")

    page.goto(f"{servidor}/cuenta.html", wait_until="networkidle")
    page.wait_for_selector(".stat-card", timeout=10_000)
    assert page.locator(".stat-card").count() >= 4, "faltan estadísticas de cuenta"
    assert page.locator("#form-perfil").count() == 1, "falta el formulario de perfil"


def test_cerrar_sesion_deja_la_cabecera_como_invitado(page, servidor):
    _registrar(page, servidor)
    assert page.locator("#btn-logout").is_visible()

    page.click("#btn-logout")
    page.wait_for_url(f"{servidor}/", timeout=10_000)
    page.wait_for_selector("#btn-logout", state="detached", timeout=10_000)
    assert page.locator(".header-actions a[href='/login.html']").is_visible(), \
        "la cabecera no vuelve al estado de invitado"


# --------------------------------------------------------------------------
# Carrito y checkout
# --------------------------------------------------------------------------
def test_anadir_al_carrito_y_gestionar_linea(page, servidor):
    _registrar(page, servidor)
    _anadir_primero_disponible(page, servidor)

    _esperar(lambda: page.locator("#cart-badge").inner_text() == "1",
             mensaje="el badge no marca 1 artículo")

    page.goto(f"{servidor}/carrito.html", wait_until="networkidle")
    page.wait_for_selector(".carrito-item", timeout=10_000)
    assert page.locator(".carrito-item").count() == 1
    assert "Total" in page.locator(".resumen").inner_text()

    # Incrementar cantidad
    page.locator('.carrito-item [data-accion="mas"]').click()
    _esperar(lambda: page.locator('.carrito-item input[type="number"]').input_value() == "2",
             mensaje="la cantidad no subió a 2")

    # Eliminar la línea
    page.locator(".carrito-item .borrar").click()
    _esperar(lambda: page.locator(".carrito-item").count() == 0,
             mensaje="la línea no se eliminó")
    assert "vacío" in page.locator("#contenido").inner_text().lower()


def test_checkout_genera_pedido_visible_en_historial(page, servidor):
    _registrar(page, servidor, nombre="Usuario Checkout")
    _anadir_primero_disponible(page, servidor)

    page.goto(f"{servidor}/checkout.html", wait_until="networkidle")
    page.fill("#nombre", "Usuario Checkout")
    page.fill("#direccion", "Calle de la Prueba 42")
    page.fill("#cp", "28001")
    page.fill("#ciudad", "Madrid")
    page.fill("#telefono", "600111222")
    page.click("#btn-pagar")
    page.wait_for_selector("text=confirmado", timeout=15_000)

    page.goto(f"{servidor}/pedidos.html", wait_until="networkidle")
    page.wait_for_selector(".fila-pedido", timeout=10_000)
    assert page.locator(".fila-pedido").count() >= 1, "el pedido no aparece en el historial"

    page.locator(".fila-pedido").first.click()
    _esperar(lambda: page.locator(".detalle-pedido").count() >= 1,
             mensaje="no se desplegó el detalle del pedido")


# --------------------------------------------------------------------------
# Administración
# --------------------------------------------------------------------------
def test_panel_de_administracion(page, servidor):
    _login(page, servidor, "admin@peluchi.es", "admin1234")
    page.wait_for_url(f"{servidor}/admin.html", timeout=15_000)
    page.wait_for_selector(".admin-stat", timeout=10_000)
    assert page.locator(".admin-stat").count() >= 4, "faltan métricas del panel"

    for pestana, filas_min in (("productos", 5), ("pedidos", 1), ("usuarios", 2)):
        page.click(f'[data-tab="{pestana}"]')
        page.wait_for_selector(".tabla tbody tr", timeout=10_000)
        n = page.locator(".tabla tbody tr").count()
        assert n >= filas_min, f"pestaña {pestana}: solo {n} filas"


# --------------------------------------------------------------------------
# Responsive
# --------------------------------------------------------------------------
def test_menu_movil_se_abre_con_hamburger(page, servidor):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{servidor}/", wait_until="networkidle")

    assert page.locator("#hamburger").is_visible(), "no se muestra el botón de menú"
    ancho = page.evaluate("document.documentElement.scrollWidth")
    assert ancho <= 400, f"desbordamiento horizontal en móvil: {ancho}px > 390px"

    page.click("#hamburger")
    clases = page.locator("#nav-list").get_attribute("class") or ""
    assert "abierto" in clases, "el menú móvil no se despliega"


# --------------------------------------------------------------------------
# Último: todo el recorrido anterior sin errores de JS
# --------------------------------------------------------------------------
def test_sin_errores_de_javascript_durante_el_recorrido(log_errores_js):
    """Acumula los errores capturados por el fixture `page` en todos los tests."""
    assert not log_errores_js, (
        "Se detectaron errores durante la navegación:\n"
        + "\n".join(log_errores_js[:20])
    )
