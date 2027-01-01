import io
import os
import re
import json
import bisect
import atexit

import hal as _hal
import linuxcnc

from qtpy import uic
from qtpy.QtCore import QTimer, QEvent, QLocale, QSettings, QObject
from qtpy.QtGui import QKeyEvent
from qtpy.QtWidgets import QWidget, QPushButton, QApplication, QLabel

from qtpyvcp.plugins import getPlugin
from qtpyvcp.actions import program_actions
from qtpyvcp.utilities.logger import getLogger
from qtpyvcp.widgets.input_widgets.gcode_text_edit import GcodeTextEdit
from qtpyvcp.widgets.display_widgets.vtk_backplot.vtk_backplot import VTKBackPlot

LOG = getLogger(__name__)


# setPlainText cria um novo QTextDocument cada vez que um NGC e carregado,
# o que descarta a defaultFont do documento. Reaplicar a fonte do widget
# (definida em probe_basic_custom.ui) para o texto do G-code respeita-la.
_original_gcode_setPlainText = GcodeTextEdit.setPlainText


def _patched_gcode_setPlainText(self, p_str):
    _original_gcode_setPlainText(self, p_str)
    self.document().setDefaultFont(self.font())


GcodeTextEdit.setPlainText = _patched_gcode_setPlainText


# Forcar MAIUSCULAS ao digitar/editar G-code. O interpretador aceita minusculas,
# mas o padrao de oficina e maiuscula (X, Z, G, M...). Interceptamos o texto do
# QKeyEvent e, se tiver letra minuscula, repassamos um evento equivalente com o
# texto ja em uppercase. Setas, backspace, atalhos (Ctrl+C/V), Enter etc. passam
# intactos porque so mexemos quando event.text() tem conteudo alfabetico.
_original_gcode_keyPressEvent = GcodeTextEdit.keyPressEvent


def _patched_gcode_keyPressEvent(self, event):
    txt = event.text()
    if txt and txt != txt.upper():
        event = QKeyEvent(
            QEvent.KeyPress, event.key(), event.modifiers(), txt.upper())
    _original_gcode_keyPressEvent(self, event)


GcodeTextEdit.keyPressEvent = _patched_gcode_keyPressEvent


# Find/Replace tambem deve inserir em MAIUSCULA. O replaceText/replaceAllText
# do qtpyvcp fazem cursor.insertText(replace) direto no documento, escapando do
# patch de keyPressEvent. Envolvemos os dois pra forcar o replace em uppercase.
_original_replaceText = GcodeTextEdit.replaceText
_original_replaceAllText = GcodeTextEdit.replaceAllText


def _patched_replaceText(self, search, replace):
    _original_replaceText(self, search, (replace or "").upper())


def _patched_replaceAllText(self, search, replace):
    _original_replaceAllText(self, search, (replace or "").upper())


GcodeTextEdit.replaceText = _patched_replaceText
GcodeTextEdit.replaceAllText = _patched_replaceAllText


# Escala do percurso no backplot (2026-10-25). O gcodemodule do LinuxCNC
# entrega as coordenadas ao canon SEMPRE em polegada, seja o programa G20 ou
# G21 (conferido no container: X10 em G21 chega como 0.3937). O VTKCanon do
# qtpyvcp 5.1.2 so' converte quando o programa e' G20; em G21 deixava em
# polegada, e o percurso saia 25,4 vezes menor que a ferramenta e os eixos,
# que sao desenhados em mm. Aqui o fator passa a depender so' da maquina.
# Vale pro backplot em Python, o padrao; o [VTK] CPP_BACKPLOT do INI esta
# desligado nesta maquina.
from qtpyvcp.widgets.display_widgets.vtk_backplot.vtk_canon import VTKCanon


def _fator_canon_para_maquina(self):
    return 25.4 if self._datasource.isMachineMetric() else 1.0


VTKCanon._program_to_machine_length_factor = _fator_canon_para_maquina


# Locale numerico C (2026-11-01). O Qt aplica o locale do sistema (pt_BR,
# virgula decimal) ao processo da tela. O interpretador que roda AQUI DENTRO
# para desenhar o backplot (gcode.parse) le o perfil do G71/G72 com funcoes
# da libc que seguem esse locale, e o desenho do programa inteiro falhava
# com "Unknown control command in o word" (so' o desenho: na usinagem o
# interpretador roda no task, sem o Qt). Conferido no container com o
# VTKCanon real: pt_BR falha na linha do G71, C desenha todos os passes.
# A interface nao depende disso (o Qt formata numeros pelo QLocale dele).
# Vale na carga do modulo e de novo a cada programa (o VTKCanon e' criado a
# cada carga), para nao depender da ordem de inicializacao.
import locale as _locale


def _locale_numerico_c():
    try:
        _locale.setlocale(_locale.LC_NUMERIC, "C")
    except _locale.Error:
        pass


_locale_numerico_c()
_vtkcanon_init_original = VTKCanon.__init__


def _vtkcanon_init_locale_c(self, *args, **kwargs):
    _locale_numerico_c()
    _vtkcanon_init_original(self, *args, **kwargs)


VTKCanon.__init__ = _vtkcanon_init_locale_c


# Ferramenta no backplot (2026-10-25): no lugar da pastilha branca, uma
# bolinha vermelha com anel em volta, como no desenho da tela de simulação.
# A bolinha fica na ponta da ferramenta, o mesmo ponto em que a pastilha do
# qtpyvcp encostava: (-xoffset, 0, -zoffset) no plano XZ, ou a origem na T0.
# A primeira ferramenta e' criada antes deste modulo carregar; o
# _wire_auto_clear_backplot chama update_tool() pra refazer com a bolinha.
from qtpyvcp.widgets.display_widgets.vtk_backplot import tool_actor as _tool_actor_mod

BOLINHA_RAIO_MM = 0.7
ANEL_RAIO_MM = 1.4
TRACO_MM = 1.6                       # traco que sai do anel pro lado da pastilha
COR_BOLINHA = (0xFF, 0x5A, 0x5F)     # rapido da paleta
COR_ANEL = (0x8C, 0x32, 0x36)        # o mesmo vermelho apagado, sobre o fundo escuro

_original_toolbit_init = _tool_actor_mod.ToolBitActor.__init__


def _direcao_da_pastilha(actor, cx, cz):
    """Para que lado fica o corpo da pastilha, olhando da ponta.

    Usa o centro da geometria que o proprio qtpyvcp montou para a pastilha
    (antes de trocarmos pela bolinha): da ponta ate' esse centro e' a
    direcao do corpo, para qualquer orientacao da tabela. None se a
    geometria for simetrica em volta da ponta (T0 ou orientacao 0)."""
    try:
        mapper = actor.GetMapper()
        if mapper is None:
            return None
        mapper.Update()
        dados = mapper.GetInput()
        pontos = dados.GetPoints() if dados is not None else None
        if pontos is None or pontos.GetNumberOfPoints() == 0:
            return None
        n = pontos.GetNumberOfPoints()
        sx = sum(pontos.GetPoint(i)[0] for i in range(n)) / n
        sz = sum(pontos.GetPoint(i)[2] for i in range(n)) / n
        dx, dz = sx - cx, sz - cz
        norma = (dx * dx + dz * dz) ** 0.5
        if norma < 1e-6:
            return None
        return dx / norma, dz / norma
    except Exception:
        return None


def _geometria_bolinha(cx, cz, raio, raio_anel, direcao=None, traco=0.0):
    import vtk
    bolinha = vtk.vtkRegularPolygonSource()
    bolinha.SetNumberOfSides(48)
    bolinha.SetRadius(raio)
    bolinha.SetCenter(cx, 0.0, cz)
    bolinha.SetNormal(0.0, 1.0, 0.0)
    bolinha.GeneratePolylineOff()     # so' o disco, sem contorno
    anel = vtk.vtkRegularPolygonSource()
    anel.SetNumberOfSides(64)
    anel.SetRadius(raio_anel)
    anel.SetCenter(cx, 0.0, cz)
    anel.SetNormal(0.0, 1.0, 0.0)
    anel.GeneratePolygonOff()
    anel.GeneratePolylineOn()
    junta = vtk.vtkAppendPolyData()
    junta.AddInputConnection(bolinha.GetOutputPort())
    junta.AddInputConnection(anel.GetOutputPort())
    if direcao is not None and traco > 0:
        dx, dz = direcao
        linha = vtk.vtkLineSource()
        linha.SetPoint1(cx + dx * raio_anel, 0.0, cz + dz * raio_anel)
        linha.SetPoint2(cx + dx * (raio_anel + traco), 0.0, cz + dz * (raio_anel + traco))
        junta.AddInputConnection(linha.GetOutputPort())
    junta.Update()
    dados = vtk.vtkPolyData()
    dados.DeepCopy(junta.GetOutput())
    cores = vtk.vtkUnsignedCharArray()
    cores.SetNumberOfComponents(3)
    cores.SetName('cores')
    # vtkPolyData guarda as linhas antes dos poligonos: anel, depois bolinha
    for _ in range(dados.GetNumberOfLines()):
        cores.InsertNextTuple3(*COR_ANEL)
    for _ in range(dados.GetNumberOfPolys()):
        cores.InsertNextTuple3(*COR_BOLINHA)
    dados.GetCellData().SetScalars(cores)
    return dados


def _toolbit_bolinha(self, datasource):
    _original_toolbit_init(self, datasource)
    try:
        if not datasource.isMachineLathe():
            return
        import vtk
        escala = 1.0 if datasource.isMachineMetric() else 1.0 / 25.4
        tool = getattr(self, 'tool', None)
        if tool is None or getattr(tool, 'id', 0) in (0, -1):
            cx = cz = 0.0
        else:
            cx = -float(getattr(tool, 'xoffset', 0.0) or 0.0)
            cz = -float(getattr(tool, 'zoffset', 0.0) or 0.0)
        direcao = _direcao_da_pastilha(self, cx, cz)
        mapper = vtk.vtkPolyDataMapper()
        mapper.SetInputData(_geometria_bolinha(cx, cz, BOLINHA_RAIO_MM * escala,
                                               ANEL_RAIO_MM * escala,
                                               direcao, TRACO_MM * escala))
        mapper.SetScalarModeToUseCellData()
        mapper.SetColorModeToDirectScalars()
        mapper.ScalarVisibilityOn()
        self.SetMapper(mapper)
        prop = self.GetProperty()
        prop.SetAmbient(1.0)          # cor chapada, sem sombreado da luz
        prop.SetDiffuse(0.0)
        prop.SetSpecular(0.0)
        prop.SetLineWidth(2.0)
        prop.SetBackfaceCulling(0)    # aparece de frente e de tras (torre traseira)
    except Exception as e:
        LOG.warning("Backplot: bolinha da ferramenta nao aplicada: %s", e)


_tool_actor_mod.ToolBitActor.__init__ = _toolbit_bolinha


# Fontes da tela (2026-10-25): Barlow Condensed e JetBrains Mono, baixadas
# do Google Fonts (licença OFL, junto em fonts/). Ficam na pasta do config
# pra irem pro torno no git pull, sem instalar nada no sistema. Quem carrega
# e' o custom_fonts do custom_config.yml, na criação da aplicação: aqui, no
# import da aba, ja' e' tarde, porque a janela principal ja' foi montada e os
# widgets medidos com a fonte de reserva ficam presos nela (texto largo e
# cortado, visto no sim). Esta funcao so' carrega se o yml nao tiver
# carregado. O SemiBold do Google Fonts vem como família própria ("Barlow
# Condensed SemiBold"), e e' por esse nome que o .qss o usa. Se alguma
# faltar, o nome cai na DejaVu equivalente, que tem largura parecida.
def _carregar_fontes_do_config():
    from qtpy.QtGui import QFont, QFontDatabase
    ja_tem = set(QFontDatabase().families())
    if {'Barlow Condensed', 'Barlow Condensed SemiBold'} <= ja_tem:
        LOG.info("Fontes do config: ja carregadas pelo custom_config.yml")
        return
    pasta = os.path.join(
        os.environ.get('CONFIG_DIR') or os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        'fonts')
    carregadas = set()
    arquivos = sorted(os.listdir(pasta)) if os.path.isdir(pasta) else []
    for nome in arquivos:
        if not nome.lower().endswith(('.ttf', '.otf')):
            continue
        fid = QFontDatabase.addApplicationFont(os.path.join(pasta, nome))
        if fid < 0:
            LOG.warning("Fonte nao carregada: %s", nome)
        else:
            carregadas.update(QFontDatabase.applicationFontFamilies(fid))
    for familia, reserva in (('Barlow Condensed', 'DejaVu Sans Condensed'),
                             ('Barlow Condensed SemiBold', 'DejaVu Sans Condensed'),
                             ('JetBrains Mono', 'DejaVu Sans Mono')):
        if familia not in carregadas:
            QFont.insertSubstitution(familia, reserva)
    LOG.info("Fontes do config: %s", ", ".join(sorted(carregadas)) or "nenhuma")


_carregar_fontes_do_config()


# O teclado virtual aparece ABAIXO do campo focado. Como o FindReplaceDialog
# abre centralizado (400x200), o teclado cobre os botoes Find/Replace/Close.
# Reposicionamos o dialog no TOPO da tela ao abrir, deixando a metade de baixo
# livre pro teclado.
_original_findDialog = GcodeTextEdit.findDialog


def _patched_findDialog(self, *args, **kwargs):
    _original_findDialog(self, *args, **kwargs)
    try:
        dlg = self.dialog
        screen = QApplication.primaryScreen().availableGeometry()
        # centraliza horizontalmente, cola no topo (com uma folga)
        x = screen.x() + (screen.width() - dlg.width()) // 2
        y = screen.y() + 20
        dlg.move(x, y)
        dlg.raise_()
    except Exception:
        pass


GcodeTextEdit.findDialog = _patched_findDialog


# =============================================================================
# HAL component 'dino_spindle' - salva RPM atual no PARA e religa na RPM salva
# =============================================================================
# Necessario para G96 (CSS): nesse modo o S e velocidade de superficie, nao RPM.
# halui.spindle.0.forward usa S literal como RPM, errado em G96. Aqui salvamos
# a RPM real (spindle.0.speed-out, calculada pelo interp pra X atual) e religamos
# via linuxcnc.command.spindle(dir, rpm) que envia EMC_SPINDLE_ON direto sem
# precisar trocar modo (funciona em AUTO paused).
#
# Pins criados em escopo de modulo pra existir antes do postgui_fix.hal:
#   save        (bit IN)  - pulsa no PARA SPINDLE: snapshot RPM atual
#   restore-cw  (bit IN)  - pulsa no LIGA M3: spindle fwd na RPM salva
#   restore-ccw (bit IN)  - pulsa no LIGA M4: spindle rev na RPM salva
#   speed-in    (float IN)- wire em spindle.0.speed-out (RPM atual comandada)
#   css-d       (float IN)- wire em motion.analog-out-05 (D do G96, setado por o<g96>)
_hal_spindle = None
_hal_pin_save = None
_hal_pin_restore_cw = None
_hal_pin_restore_ccw = None
_hal_pin_speed_in = None
_hal_pin_css_d = None

try:
    _hal_spindle = _hal.component('dino_spindle')
    _hal_pin_save = _hal_spindle.newpin('save', _hal.HAL_BIT, _hal.HAL_IN)
    _hal_pin_restore_cw = _hal_spindle.newpin('restore-cw', _hal.HAL_BIT, _hal.HAL_IN)
    _hal_pin_restore_ccw = _hal_spindle.newpin('restore-ccw', _hal.HAL_BIT, _hal.HAL_IN)
    _hal_pin_speed_in = _hal_spindle.newpin('speed-in', _hal.HAL_FLOAT, _hal.HAL_IN)
    _hal_pin_css_d = _hal_spindle.newpin('css-d', _hal.HAL_FLOAT, _hal.HAL_IN)
    _hal_spindle.ready()
    atexit.register(lambda: _hal_spindle.exit() if _hal_spindle else None)
except _hal.error as e:
    # Reload em dev: componente ja existe. Nao quebrar.
    print("[customs.py] HAL component dino_spindle: {}".format(e))


# QUEBRA RESSONANCIA (M103/M105, ver quebra_ressonancia.hal). Aqui saem os
# ajustes do quadro da CUSTOMS; quem varia a rotacao e' o HAL.
#   amplitude     (float OUT) - % / 100
#   frequencia    (float OUT) - 1 / tempo do loop
#   rpm-max / -min(float OUT) - teto do G96 D (fora do G96, sem teto aqui)
#   rosca         (bit OUT)   - G33/G76 em execucao: suspende a variacao
#   ligada        (bit IN)    - M103 dado
#   ativa         (bit IN)    - variando agora
_hal_quebra = None
_SEM_TETO = 1e9
try:
    _q = _hal.component('dino_quebra')
    for _n in ('amplitude', 'frequencia', 'rpm-max', 'rpm-min'):
        _q.newpin(_n, _hal.HAL_FLOAT, _hal.HAL_OUT)
    _q.newpin('rosca', _hal.HAL_BIT, _hal.HAL_OUT)
    for _n in ('ligada', 'ativa', 'trava'):
        _q.newpin(_n, _hal.HAL_BIT, _hal.HAL_IN)
    _q['amplitude'] = 0.0
    _q['frequencia'] = 0.25
    _q['rpm-max'], _q['rpm-min'] = _SEM_TETO, -_SEM_TETO
    _q.ready()
    _hal_quebra = _q
    atexit.register(lambda: _hal_quebra.exit() if _hal_quebra else None)
except _hal.error as e:
    print("[customs.py] HAL component dino_quebra: {}".format(e))


# Botoes do painel que precisam da INTERFACE, nao so' do HAL:
#   manual       -> abre a aba JOG do painel direito, onde fica o
#                   INCREMENTO MPG (pedido do operador 2026-10-25; antes
#                   abria o EDITAR, mas o editor agora e' sempre editavel).
#                   O modo manual em si quem faz e' o halui, direto no HAL.
#   rodar-linha  -> aperta o EXEC. DA LINHA (arma o programa na linha e
#                   deixa pausado; quem usina e' o INICIAR depois).
#   passo        -> passa pro proximo incremento de jog (1 / .5 / .1 /
#                   .05 / .01 mm). E' o botao que antes armava o MPG.
#   limpar-avisos-> tira os avisos empilhados da tela. E' o RESET fisico
#                   (GPIO.022), que ja' faz estop-reset + liga maquina.
#   auto         -> vai pra aba PRINCIPAL, a que mostra o G-code. E' o
#                   espelho do manual: um poe pra jogar com o volante, o
#                   outro poe pra olhar o programa rodar.
#
# Os pinos sao criados em escopo de modulo pra ja existirem quando o
# probe_basic_postgui_fix.hal for lido.
_hal_painel = None
_hal_pin_manual = None
_hal_pin_rodar_linha = None
_hal_pin_passo = None
_hal_pin_limpar = None
_hal_pin_auto = None

try:
    _hal_painel = _hal.component('dino_painel')
    _hal_pin_manual = _hal_painel.newpin('manual', _hal.HAL_BIT, _hal.HAL_IN)
    _hal_pin_rodar_linha = _hal_painel.newpin('rodar-linha', _hal.HAL_BIT,
                                              _hal.HAL_IN)
    _hal_pin_passo = _hal_painel.newpin('passo', _hal.HAL_BIT, _hal.HAL_IN)
    _hal_pin_limpar = _hal_painel.newpin('limpar-avisos', _hal.HAL_BIT,
                                         _hal.HAL_IN)
    _hal_pin_auto = _hal_painel.newpin('auto', _hal.HAL_BIT, _hal.HAL_IN)
    _hal_painel.ready()
    atexit.register(lambda: _hal_painel.exit() if _hal_painel else None)
except _hal.error as e:
    # Reload em dev: componente ja existe. Nao quebrar.
    print("[customs.py] HAL component dino_painel: {}".format(e))


class BotoesDoPainel:
    """Botoes fisicos cuja acao mora na interface, nao no HAL.

    Todos agem so' na BORDA de subida: segurar o botao faz uma vez so'.
    O jeito mais seguro de executar a acao e' CLICAR no mesmo botao da
    tela, em vez de repetir a logica dele aqui — assim o caminho e' o
    mesmo que o dedo do operador percorre, com as mesmas travas.
    """

    def __init__(self):
        self._anterior = {}
        self._timer = QTimer()
        self._timer.timeout.connect(self._poll)
        self._timer.start(50)

    def _acoes(self):
        return (("manual", _hal_pin_manual, self._abrir_jog),
                ("rodar-linha", _hal_pin_rodar_linha, self._exec_da_linha),
                ("passo", _hal_pin_passo, self._proximo_passo),
                ("limpar-avisos", _hal_pin_limpar, _limpar_avisos),
                ("auto", _hal_pin_auto, self._tela_principal))

    def _poll(self):
        for nome, pino, acao in self._acoes():
            if pino is None:
                continue
            try:
                agora = bool(pino.value)
            except Exception:
                continue
            if agora and not self._anterior.get(nome, False):
                try:
                    acao()
                except Exception:
                    LOG.exception("Painel: falha no botao %s", nome)
            self._anterior[nome] = agora

    @staticmethod
    def _achar(nome):
        for top in QApplication.topLevelWidgets():
            achado = top.findChild(QPushButton, nome)
            if achado is not None:
                return achado
        return None

    @classmethod
    def _abrir_jog(cls):
        """Abre a aba JOG do painel direito, a do INCREMENTO MPG.

        Se ja' estiver aberta nao faz nada. As abas do painel direito sao
        autoExclusive, entao clicar na que ja' esta aberta nao a fecha —
        mas tambem nao custa nada evitar o clique."""
        aba = cls._achar("jog_tab")
        if aba is None:
            LOG.warning("MANUAL: aba JOG nao encontrada")
            return
        if aba.isChecked():
            return
        aba.click()
        LOG.info("MANUAL no painel: aba JOG aberta")

    @classmethod
    def _exec_da_linha(cls):
        """Aperta o EXEC. DA LINHA do painel de botoes.

        Nao repete a logica aqui de proposito: o proprio
        _run_from_line_armed ja' decide de onde vem a linha (SET LINE N
        aceso ou cursor do editor) e so' atua com o interpretador IDLE,
        entao um toque no meio de um corte nao faz nada."""
        botao = cls._achar("run_from_line_bottom_btn") \
            or cls._achar("run_from_here_top_btn")
        if botao is None:
            LOG.warning("RODAR DA LINHA: botao EXEC. DA LINHA nao encontrado")
            return
        botao.click()
        LOG.info("RODAR DA LINHA pelo painel")


    @staticmethod
    def _tela_principal():
        """AUTO no painel -> vai pra aba PRINCIPAL, a do G-code.

        E' o espelho do MANUAL, que abre o JOG: um poe a tela pra
        jogar com o volante, o outro pra olhar o programa rodar.

        Acha a aba pelo objectName do widget (`main_tab`), nao pelo texto:
        o titulo leva o atalho ("PRINCIPAL  CTRL+1") e ja' mudou uma vez.
        """
        from qtpy.QtWidgets import QTabWidget
        abas = None
        for top in QApplication.topLevelWidgets():
            abas = abas or top.findChild(QTabWidget, "tabWidget")
        if abas is None:
            LOG.warning("AUTO: tabWidget nao encontrado")
            return
        for i in range(abas.count()):
            if abas.widget(i).objectName() == "main_tab":
                if abas.currentIndex() != i:
                    abas.setCurrentIndex(i)
                    LOG.info("AUTO no painel: aba PRINCIPAL")
                return
        LOG.warning("AUTO: aba PRINCIPAL (main_tab) nao esta na barra")

    @staticmethod
    def _proximo_passo():
        """Passa pro proximo passo do VOLANTE, como se tivesse clicado.

        O alvo e' o `jog_increment` da aba JOG do painel direito (antes
        morava na aba CUSTOMS) — o widget customizado
        do mpg_button.py, com 0.005 / 0.01 / 0.05 / 0.1 mm por clique do
        volante. E' ele que publica `qtpyvcp.jog-increment.scale`, que vai
        pros jog-scale dos joints.

        NAO e' o `jogincrement` da tela principal: aquele e' o incremento
        generico do LinuxCNC (inclui CONT, jog continuo) e nao mexe na
        escala do volante. Clicar nele deixava a tela mostrando um valor e
        o volante andando outro — foi o que o teste no sim mostrou.

        Clicar no botao e' o mesmo caminho do dedo do operador: a
        preferencia e' gravada e o pino HAL publicado pelo proprio widget,
        sem precisarmos saber como.

        Da' a volta no fim da fileira: do mais grosso volta pro mais fino.
        """
        from qtpy.QtWidgets import QAbstractButton
        fileira = None
        for top in QApplication.topLevelWidgets():
            fileira = fileira or top.findChild(QWidget, "jog_increment")
        if fileira is None:
            LOG.warning("PASSO: seletor de incremento do volante nao encontrado")
            return
        botoes = [b for b in fileira.findChildren(QAbstractButton)
                  if b.isCheckable()]
        if not botoes:
            LOG.warning("PASSO: seletor de incremento vazio")
            return
        atual = next((i for i, b in enumerate(botoes) if b.isChecked()), -1)
        proximo = botoes[(atual + 1) % len(botoes)]
        proximo.setChecked(True)      # o grupo e' exclusivo: dispara idToggled
        LOG.info("PASSO do painel: volante agora anda %s por clique",
                 proximo.text())
        try:
            getPlugin('notifications').captureMessage(
                'info', u"Passo do volante: %s" % proximo.text())
        except Exception:
            pass


_painel_botoes = None


def _start_painel_manual():
    global _painel_botoes
    if _painel_botoes is None:
        _painel_botoes = BotoesDoPainel()


class SpindleSaveRestore:
    """Poll 50ms detecta rising edge nos pins save/restore-cw/restore-ccw.
       Sempre rastreia ultima RPM nao-zero (entao funciona mesmo se snapshot
       acontecer ja com spindle parando). cmd.spindle envia comando direto sem
       trocar modo - funciona em AUTO paused."""

    def __init__(self):
        self._last_nonzero = 0.0
        self._saved = 0.0
        self._prev_save = False
        self._prev_cw = False
        self._prev_ccw = False
        self._cmd = linuxcnc.command()
        self._timer = QTimer()
        self._timer.timeout.connect(self._poll)
        self._timer.start(50)

    def _poll(self):
        if _hal_pin_save is None:
            return
        try:
            cur_speed = abs(float(_hal_pin_speed_in.value))
            save = bool(_hal_pin_save.value)
            cw = bool(_hal_pin_restore_cw.value)
            ccw = bool(_hal_pin_restore_ccw.value)
        except Exception:
            return

        if cur_speed > 0.1:
            self._last_nonzero = cur_speed

        if save and not self._prev_save:
            self._saved = self._last_nonzero

        if cw and not self._prev_cw and self._saved > 0:
            try:
                self._cmd.spindle(linuxcnc.SPINDLE_FORWARD, self._saved)
            except Exception as e:
                print("[dino_spindle] cmd.spindle FWD {} falhou: {}".format(self._saved, e))

        if ccw and not self._prev_ccw and self._saved > 0:
            try:
                self._cmd.spindle(linuxcnc.SPINDLE_REVERSE, self._saved)
            except Exception as e:
                print("[dino_spindle] cmd.spindle REV {} falhou: {}".format(self._saved, e))

        self._prev_save = save
        self._prev_cw = cw
        self._prev_ccw = ccw


_spindle_controller = None


def _start_spindle_controller():
    global _spindle_controller
    if _spindle_controller is None:
        _spindle_controller = SpindleSaveRestore()


def _find_tooltable():
    """Acha o widget WearToolTable de forma robusta.

    findChild(QWidget, "tooltable") a partir de topLevelWidgets falhava em
    runtime (aviso 'Nao achei a tabela'); allWidgets() enumera TODO widget
    vivo independente da arvore de janelas, e casamos por objectName OU
    isinstance da classe real (mesma instancia de modulo: o .ui promove via
    header dino_widgets.wear_tool_table -> mesmo sys.modules)."""
    try:
        from dino_widgets.wear_tool_table import WearToolTable
    except Exception:
        WearToolTable = None
    for w in QApplication.allWidgets():
        try:
            if w.objectName() == "tooltable" or \
               (WearToolTable is not None and isinstance(w, WearToolTable)):
                if hasattr(w, "clearWearAxisCurrentTool"):
                    return w
        except RuntimeError:
            continue  # widget C++ ja destruido
    return None


def _wire_touch_off_wear_clear():
    # Apos touch_off_x/z, zera o desgaste correspondente da ferramenta atual
    # (comportamento Fanuc: touch redefine o offset total e o wear daquele eixo
    # volta a zero).
    from qtpy.QtWidgets import QAbstractButton
    btn_x = None
    btn_z = None
    for top in QApplication.topLevelWidgets():
        if btn_x is None:
            btn_x = top.findChild(QAbstractButton, "touch_off_x")
        if btn_z is None:
            btn_z = top.findChild(QAbstractButton, "touch_off_z")
        if btn_x is not None and btn_z is not None:
            break

    def _clear(axis):
        tbl = _find_tooltable()
        slot = getattr(tbl, "clearWearAxisCurrentTool", None) if tbl else None
        if slot is not None:
            slot(axis)

    if btn_x is not None:
        btn_x.clicked.connect(lambda _=False: _clear('x'))
    if btn_z is not None:
        btn_z.clicked.connect(lambda _=False: _clear('z'))


def _find_offsettable():
    """Acha o widget WearOffsetTable (tabela ZERO PECA) — mesmo esquema
    robusto do _find_tooltable (allWidgets + objectName OU isinstance)."""
    try:
        from dino_widgets.wear_offset_table import WearOffsetTable
    except Exception:
        WearOffsetTable = None
    for w in QApplication.allWidgets():
        try:
            if w.objectName() == "offset_table" or \
               (WearOffsetTable is not None and isinstance(w, WearOffsetTable)):
                if hasattr(w, "clearWearAxisActive"):
                    return w
        except RuntimeError:
            continue  # widget C++ ja destruido
    return None


def _wire_offset_zero_wear_clear():
    """ZERO X / ZERO Z / ZERO ALL tambem zeram o WEAR daquele eixo do
    zero-peca ATIVO (igual o touch-off zera o wear da ferramenta): o botao
    reescreve o offset total via G10 L20, entao um desgaste residual viraria
    'geometria fantasma' na tabela ZERO PECA (geom = total - wear).

    Em vez de amarrar em objectNames, varre TODOS os MDIButtons cujo comando
    zera eixo via G10 L20 (contem X0/Z0 literal) — pega o painel do offset
    DRO (zero_x/z_button_offset), o DRO principal (zero_x/z/all_button) e
    qualquer botao futuro com o mesmo padrao."""
    from qtpy.QtWidgets import QAbstractButton

    def _clear(axes):
        tbl = _find_offsettable()
        if tbl is None:
            LOG.warning("Zero-peca: tabela de offsets nao achada p/ zerar wear")
            return
        for ax in axes:
            try:
                tbl.clearWearAxisActive(ax)
            except Exception as e:
                LOG.warning("Zero-peca: falha zerando wear %s: %s", ax, e)

    wired = 0
    for w in QApplication.allWidgets():
        try:
            if not isinstance(w, QAbstractButton):
                continue
            cmd = w.property('MDICommand')
        except RuntimeError:
            continue
        if not cmd:
            continue
        cmd = str(cmd).upper()
        if 'G10 L20' not in cmd:
            continue
        axes = tuple(ax for ax, tag in (('x', 'X0'), ('z', 'Z0')) if tag in cmd)
        if not axes:
            continue
        w.clicked.connect(lambda _=False, a=axes: _clear(a))
        wired += 1
    LOG.info("Zero-peca: %d botoes ZERO ligados ao auto-zero do wear", wired)


def _run_from_line_armed(editor, set_line_n=None):
    """RUN FROM LINE: arma o programa na linha PAUSADO.

    Fonte da linha:
      - se o SET LINE N estiver aceso e tiver uma linha salva -> usa a salva;
      - senao -> usa a linha do cursor no editor.

    Em vez de rodar direto, posiciona o interp na linha e pausa. So usina quando
    o operador apertar Cycle Start/Resume. So atua se o programa estiver IDLE
    (nao reinicia no meio de um corte em andamento)."""
    STATUS = getPlugin('status')
    try:
        interp = STATUS.interp_state.value
    except Exception:
        interp = None
    if interp != linuxcnc.INTERP_IDLE:
        return

    line = None
    if set_line_n is not None:
        line = set_line_n.active_line()   # None se botao apagado / sem linha salva
    if line is None:
        line = editor.getCurrentLine()

    program_actions.run(line)     # AUTO_RUN a partir da linha (seta modo AUTO internamente)
    program_actions.pause()       # AUTO_PAUSE imediato -> arma pausado, antes de qualquer movimento

    # Backstop: reassere o pause apos o task controller transicionar pra RUNNING,
    # cobrindo a corrida AUTO_RUN/AUTO_PAUSE (pausar ja-pausado e no-op).
    def _ensure_paused():
        try:
            if STATUS.interp_state.value != linuxcnc.INTERP_PAUSED:
                program_actions.pause()
        except Exception:
            pass
    QTimer.singleShot(120, _ensure_paused)

    # Aviso na tela (plugin notifications vem habilitado no ProbeBasic).
    # Some sozinho quando o operador aperta CYCLE START (interp sai de PAUSED).
    try:
        notif = getPlugin('notifications')
        notif.captureMessage(
            'info',
            u"Programa armado na linha {}. Aperte CYCLE START para iniciar.".format(line))
        _dismiss_armed_notice_on_resume(notif)
    except Exception:
        pass


def _dismiss_armed_notice_on_resume(notif):
    """Fecha o aviso de 'programa armado' assim que o programa sai do PAUSED
    (operador apertou CYCLE START/Resume). Captura o widget recem-criado e o
    remove via o mesmo caminho do botao X (NativeNotification.onClicked)."""
    disp = getattr(notif, 'notification_dispatcher', None)
    msgs = getattr(disp, 'activeMessages', None) if disp is not None else None
    if not msgs:
        return
    widget = msgs[-1]  # a notificacao que acabamos de inserir

    STATUS = getPlugin('status')
    state = {'done': False}
    # Conecta direto no sinal (qtpyvcp DataChannel.notify nao tem 'remove');
    # guardamos o signal pra desconectar depois.
    signal = STATUS.interp_state.signal

    def _close(*_a, **_k):
        if state['done']:
            return
        state['done'] = True
        try:
            signal.disconnect(_on_interp)
        except (TypeError, RuntimeError):
            pass
        # Fecha do mesmo jeito que o botao X faria, se ainda estiver na tela.
        try:
            if widget in disp.activeMessages:
                disp.mainLayout.removeWidget(widget)
                disp.activeMessages.remove(widget)
                widget.deleteLater()
                disp.nMessages -= 1
                if disp.nMessages <= 0:
                    disp.hide()
        except Exception:
            pass

    def _on_interp(*_a, **_k):
        # PAUSED -> qualquer outro estado = resume/stop: dispensa o aviso.
        try:
            if STATUS.interp_state.value != linuxcnc.INTERP_PAUSED:
                _close()
        except Exception:
            _close()

    signal.connect(_on_interp)
    # Backstop: se nada acontecer, o aviso some em 60s pra nao ficar preso.
    QTimer.singleShot(60000, _close)


class _SetLineN:
    """Gerencia o botao 'SET LINE N' (checkable) do editor.

    - Aceso: memoriza a linha do cursor no momento do clique e o RUN FROM LINE
      passa a usar essa linha fixa (ignora o cursor). O botao mostra 'LINE N XX'.
    - Apagado: RUN FROM LINE volta a usar o cursor. Texto volta a 'SET LINE N'.
    - Persiste por PROGRAMA: a linha e salva em QSettings chaveada pelo caminho do
      NGC carregado (STATUS.file), entao cada arquivo lembra a propria linha entre
      sessoes. Ao trocar de arquivo, recarrega o estado salvo daquele arquivo.
    """

    def __init__(self, btn, editor):
        self._btn = btn
        self._editor = editor
        self._settings = QSettings("DinoEvo", "RunFromLineN")
        self._cur_file = None
        btn.setCheckable(True)
        btn.toggled.connect(self._on_toggled)
        STATUS = getPlugin('status')
        STATUS.file.notify(self._on_file_change)
        self._on_file_change(STATUS.file.value)

    def _key(self, path):
        # chave por arquivo; '' se nenhum arquivo carregado
        return "line/{}".format(path or "")

    def _on_file_change(self, path, *_a, **_k):
        self._cur_file = path
        saved = self._settings.value(self._key(path), None)
        try:
            saved = int(saved) if saved is not None else None
        except (TypeError, ValueError):
            saved = None
        # Ajusta o botao ao estado salvo do arquivo, sem disparar save de volta.
        self._btn.blockSignals(True)
        self._btn.setChecked(saved is not None)
        self._btn.blockSignals(False)
        self._refresh_text(saved)

    def _on_toggled(self, checked):
        if checked:
            line = self._editor.getCurrentLine()
            self._settings.setValue(self._key(self._cur_file), int(line))
            self._settings.sync()
            self._refresh_text(line)
        else:
            self._settings.remove(self._key(self._cur_file))
            self._settings.sync()
            self._refresh_text(None)

    def _refresh_text(self, line):
        if line is not None:
            self._btn.setText("LINHA N {}".format(line))
        else:
            self._btn.setText("DEF. LINHA N")

    def active_line(self):
        """Linha salva se o botao estiver aceso; senao None (usa cursor)."""
        if not self._btn.isChecked():
            return None
        saved = self._settings.value(self._key(self._cur_file), None)
        try:
            return int(saved) if saved is not None else None
        except (TypeError, ValueError):
            return None


def _find_button(name):
    """Acha um botao por objectName de forma robusta (allWidgets), igual
    _find_tooltable. findChild a partir de topLevelWidgets e fragil pra botoes
    que vivem em sub-widgets carregados a parte (ex.: user_buttons via
    uic.loadUi) — o mesmo motivo do bug da tooltable (commit e45d73f)."""
    for w in QApplication.allWidgets():
        try:
            if isinstance(w, QPushButton) and w.objectName() == name:
                return w
        except RuntimeError:
            continue  # widget C++ ja destruido
    return None


# Decisão do operador em 2026-10-25: o editor de G-code fica sempre
# editável, sem depender da aba EDIT. Para voltar a travar o editor fora
# da aba EDIT, ponha False aqui.
_EDITOR_SEMPRE_EDITAVEL = True


def _wire_gcode_top_buttons():
    """Conecta os botoes 'RUN FROM LINE' e 'SET LINE N' aos metodos do editor
    de G-code. Com _EDITOR_SEMPRE_EDITAVEL desligado, o editor comeca
    READ-ONLY e so fica editavel no modo EDIT (ver _wire_edit_mode).
    SAVE/FIND/COPY/PASTE agora moram na aba EDIT.

    SET LINE N e RUN FROM LINE (de baixo) moram nos user_buttons (widget
    carregado por uic.loadUi), entao sao achados por _find_button/allWidgets,
    nao por findChild (que falha pra sub-widgets — ver tooltable, e45d73f)."""
    editor = None
    for top in QApplication.topLevelWidgets():
        editor = top.findChild(GcodeTextEdit, "gcodetextedit_2") \
            or top.findChild(GcodeTextEdit, "gcodetextedit")
        if editor is not None:
            break
    if editor is None:
        return

    # Comeca travado; o modo EDIT destrava (evita edicao acidental).
    # Com _EDITOR_SEMPRE_EDITAVEL ligado, já começa destravado.
    editor.EditorReadOnly(not _EDITOR_SEMPRE_EDITAVEL)

    run_btn = _find_button("run_from_here_top_btn")
    set_n_btn = _find_button("set_line_n_top_btn")
    # Botao 'RUN FROM LINE' do painel inferior (era o MIST). Mesma logica.
    run_btn_bottom = _find_button("run_from_line_bottom_btn")

    set_line_n = None
    if set_n_btn is not None:
        set_line_n = _SetLineN(set_n_btn, editor)
        # guarda a ref no widget pra nao ser coletada pelo GC
        set_n_btn._dino_set_line_n = set_line_n

    for rb in (run_btn, run_btn_bottom):
        if rb is not None:
            try:
                rb.clicked.disconnect()
            except (TypeError, RuntimeError):
                pass
            rb.clicked.connect(
                lambda _=False, ed=editor, sln=set_line_n: _run_from_line_armed(ed, sln))


# Decisao do operador em 2026-10-15: TODOS os atalhos valem durante a
# edicao de G-code. Para voltar a bloquear, ponha True aqui.
#
# O que isso significa, medido no proprio config:
#   R        -> era Executar Programa; o atalho saiu do .ui em 2026-10-25
#               (R e' raio de arco, plano do ciclo, degressao do G76, e
#               digitar um raio disparava o programa)
#   setas    -> jog pelo teclado; desligado em 2026-10-25, ver
#               _wire_sem_jog_teclado
#   O        -> Abrir arquivo      ... e o e' a letra das sub-rotinas
#   F1/F2    -> E-STOP / liga maquina
#   F7/F8    -> neblina / refrigerante
#   Ctrl+R   -> recarrega e descarta o que estiver digitado
#   Ctrl+Q   -> fecha o LinuxCNC
_BLOQUEAR_ATALHOS_NO_EDIT = False


class _EditShortcutBlocker(QObject):
    """Event filter: enquanto o editor estiver EDITAVEL (modo EDIT), impede que
    atalhos globais do LinuxCNC (jog por teclado, F-keys de spindle/coolant,
    home, etc.) disparem enquanto se digita o G-code.

    Mecanismo canonico do Qt: quando uma tecla casa com um shortcut, o Qt manda
    um evento ShortcutOverride ao widget focado ANTES de acionar o atalho. Se
    aceitarmos esse evento, a tecla e entregue como digitacao normal ao editor
    em vez de acionar o atalho -> nenhum eixo se move / nada liga por engano.

    Fora do modo EDIT o editor e read-only, entao o filtro fica inerte.

    EXCECAO: Ctrl+1..Ctrl+9 (troca de aba), Ctrl+S (salvar) e F6 (procurar
    M6) passam. Nenhum dos tres mexe na maquina — mudam o que esta na tela
    ou gravam o arquivo que esta sendo editado.
    Ctrl+R continua bloqueado de proposito: e' o Recarregar do menu, que
    descartaria o que estivesse sendo digitado."""

    def __init__(self, editor):
        super(_EditShortcutBlocker, self).__init__(editor)
        self._editor = editor

    @staticmethod
    def _troca_de_aba(event):
        """Atalhos que continuam valendo durante a edicao: trocar de aba
        (Ctrl+1..9), salvar (Ctrl+S) e procurar M6 (F6). Nenhum dos tres
        mexe na maquina — mudam o que aparece na tela ou gravam o arquivo
        que esta sendo editado."""
        from qtpy.QtCore import Qt
        if event.key() == Qt.Key_F6:
            return True
        if not (event.modifiers() & Qt.ControlModifier):
            return False
        return (Qt.Key_1 <= event.key() <= Qt.Key_9) or event.key() == Qt.Key_S

    def eventFilter(self, obj, event):
        try:
            if event.type() == QEvent.ShortcutOverride and not self._editor.isReadOnly():
                if self._troca_de_aba(event):
                    return False          # deixa o atalho da aba disparar
                # Aceita -> Qt entrega como KeyPress normal ao editor,
                # nao dispara o shortcut global.
                event.accept()
                return True
        except Exception:
            pass
        return False


def _wire_edit_mode():
    """Modo EDIT (aba do painel direito): destrava o editor SO quando a aba EDIT
    esta selecionada; senao mantem read-only. Tambem bloqueia atalhos de teclado
    enquanto edita (seguranca: nao mover eixos / ligar spindle sem querer) —
    menos o Ctrl+1..Ctrl+9 das abas, que so mudam o que aparece na tela.
    Wira os botoes da aba EDIT (FIND/REPL, SAVE, COPIAR, COLAR)."""
    editor = edit_tab = None
    find_b = save_b = copy_b = paste_b = None
    for top in QApplication.topLevelWidgets():
        editor = editor or top.findChild(GcodeTextEdit, "gcodetextedit_2") \
            or top.findChild(GcodeTextEdit, "gcodetextedit")
        edit_tab = edit_tab or top.findChild(QPushButton, "edit_tab")
        find_b = find_b or top.findChild(QPushButton, "edit_find_btn")
        save_b = save_b or top.findChild(QPushButton, "edit_save_btn")
        copy_b = copy_b or top.findChild(QPushButton, "edit_copy_btn")
        paste_b = paste_b or top.findChild(QPushButton, "edit_paste_btn")
    if editor is None:
        return

    # Bloqueador de atalhos: so entra se _BLOQUEAR_ATALHOS_NO_EDIT estiver
    # ligado (ver o comentario na classe). Desligado, todos os atalhos do
    # LinuxCNC valem enquanto se digita — inclusive R, que roda o programa.
    if _BLOQUEAR_ATALHOS_NO_EDIT:
        blocker = _EditShortcutBlocker(editor)
        editor.installEventFilter(blocker)
        editor._dino_shortcut_blocker = blocker
        LOG.info("Modo EDIT: atalhos bloqueados durante a edicao")
    else:
        LOG.warning("Modo EDIT: atalhos LIVRES durante a edicao — 'R' executa "
                    "o programa, cuidado ao digitar raio de arco")

    # Gate: aba EDIT aceso -> destrava; apagado -> trava.
    # Com _EDITOR_SEMPRE_EDITAVEL ligado não tem gate: o editor nunca trava.
    if _EDITOR_SEMPRE_EDITAVEL:
        editor.EditorReadOnly(False)
    elif edit_tab is not None:
        def _on_edit_toggled(checked, ed=editor):
            ed.EditorReadOnly(not checked)
        edit_tab.toggled.connect(_on_edit_toggled)
        # estado inicial coerente (aba comeca desmarcada -> read-only)
        editor.EditorReadOnly(not edit_tab.isChecked())

    # Botoes da aba EDIT
    if find_b is not None:
        find_b.clicked.connect(lambda _=False, ed=editor: ed.findDialog())
    if save_b is not None:
        save_b.clicked.connect(lambda _=False, ed=editor: ed.saveFile())

    # Ctrl+S salva, como em qualquer editor. So vale com o editor destravado
    # (modo EDIT); fora dele a tecla nao faz nada, pra nao gravar por engano
    # um arquivo que o operador nem abriu pra editar.
    from qtpy.QtCore import Qt as _Qt
    from qtpy.QtGui import QKeySequence
    from qtpy.QtWidgets import QShortcut

    def _salvar_pelo_teclado(ed=editor, botao=save_b):
        if ed.isReadOnly():
            return
        if botao is not None:
            botao.click()          # mesmo caminho do botao SALVAR
        else:
            ed.saveFile()
        LOG.info("G-code salvo pelo Ctrl+S")

    atalho_salvar = QShortcut(QKeySequence.Save, editor.window())
    atalho_salvar.setContext(_Qt.WindowShortcut)
    atalho_salvar.activated.connect(_salvar_pelo_teclado)
    editor._dino_atalho_salvar = atalho_salvar     # ref pro GC nao levar
    if copy_b is not None:
        copy_b.clicked.connect(lambda _=False, ed=editor: ed.copy())
    if paste_b is not None:
        paste_b.clicked.connect(lambda _=False, ed=editor: ed.paste())


def _wire_auto_clear_backplot():
    """Backplot: rastro, logo, pan e enquadramento.

    Auto-limpa o rastro (clearLivePlot) em:
       - carga de novo NGC (STATUS.file)
       - inicio de execucao (interp IDLE -> READING/WAITING)
       - fim de execucao (interp READING/WAITING -> IDLE)
    e enquadra no programa SO quando o arquivo e' outro (ver abaixo)."""
    backplot = None
    for top in QApplication.topLevelWidgets():
        backplot = top.findChild(VTKBackPlot, "vtkbackplot")
        if backplot is not None:
            break
    if backplot is None:
        return

    # Mascote CyberDino (Mordida de rosca) com o nome centralizado embaixo,
    # no canto inferior direito do backplot. Arte: logo/cyberdino-simulador.svg.
    # vtkLogoRepresentation SEM widget precisa de SetRenderer() +
    # BuildRepresentation() explicitos (sem isso a geometria nao e construida
    # e nada aparece). Adiada 3s pro render window GL ja estar inicializado.
    # A mesma funcao poe a marca EVO com a frase no canto superior esquerdo
    # (2027-01-01, pedido do Edson). Arte: logo/x2-horizontal-slogan-claro.svg,
    # a marca X2 com o slogan na composicao usada no menu do ERP.
    def _add_backplot_logo(arquivo, canto, caixa, opacidade, bp=backplot):
        try:
            import vtk
            logo_path = os.path.join(
                os.environ.get('CONFIG_DIR') or os.path.dirname(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                'logo', arquivo)
            if not os.path.exists(logo_path):
                print("[customs.py] logo nao encontrada: %s" % logo_path)
                return
            reader = vtk.vtkPNGReader()
            reader.SetFileName(logo_path)
            reader.Update()
            logo_rep = vtk.vtkLogoRepresentation()
            logo_rep.SetImage(reader.GetOutput())
            logo_rep.SetRenderer(bp.renderer)     # <- essencial sem widget
            # Sem ProportionalResizeOn a arte (1.29:1) sairia deformada para
            # caber na caixa abaixo.
            logo_rep.ProportionalResizeOn()
            logo_rep.SetPosition(*canto)          # fracao da tela, de baixo p/ cima
            logo_rep.SetPosition2(*caixa)         # caixa maxima; a proporcao da arte manda
            # O mascote e' colorido: em 0.50 o petroleo some no fundo escuro.
            # 0.80 aparece sem competir com as linhas do percurso.
            logo_rep.GetImageProperty().SetOpacity(opacidade)
            # De fabrica a textura da logo vem sem suavizacao e a arte, que e'
            # maior que o espaco na tela, sai serrilhada. O VTK nao da acesso
            # direto a textura; chega-se nela pelos atores da representacao.
            try:
                atores = vtk.vtkPropCollection()
                logo_rep.GetActors2D(atores)
                for i in range(atores.GetNumberOfItems()):
                    ator = atores.GetItemAsObject(i)
                    if ator.IsA('vtkTexturedActor2D') and ator.GetTexture():
                        ator.GetTexture().InterpolateOn()
                        ator.GetTexture().MipmapOn()
            except Exception as e:
                LOG.warning("Backplot: logo sem suavizacao: %s", e)
            logo_rep.BuildRepresentation()        # <- constroi a geometria
            bp.renderer.AddViewProp(logo_rep)
            # ref pra nao ser coletado + refresh
            bp._logos = getattr(bp, '_logos', []) + [(reader, logo_rep)]
            try:
                bp.renderer.GetRenderWindow().Render()
            except Exception:
                pass
        except Exception as e:
            print("[customs.py] logo no backplot falhou: {}".format(e))
    # ATIVA desde 2026-08-02, com a arte oficial (marca X2 desde 2026-12-30).
    # Para desligar, troque True -> False.
    _LOGO_BACKPLOT_ATIVA = True
    if _LOGO_BACKPLOT_ATIVA:
        QTimer.singleShot(3000, lambda: _add_backplot_logo(
            'cyberdino-simulador.png', (0.79, 0.03), (0.19, 0.28), 0.80))
        QTimer.singleShot(3000, lambda: _add_backplot_logo(
            'x2-horizontal-slogan-claro.png', (0.02, 0.82), (0.24, 0.15), 0.80))

    # PAN sempre ativo: o botao mouse do backplot faz pan por padrao (sem
    # precisar apertar PAN toda vez). Deixa o pan_button 'checked' pra refletir.
    try:
        backplot.enable_panning(True)
        for top in QApplication.topLevelWidgets():
            pan_btn = top.findChild(QPushButton, "pan_button")
            if pan_btn is not None:
                pan_btn.setChecked(True)
                break
    except Exception:
        pass

    # Cores do percurso (2026-10-25, tela de simulação). O VTKBackPlot monta
    # o path_colors no __init__, antes do .qss aplicar traverseColor,
    # feedColor e arcfeedColor; sem este repasse as propriedades ficam
    # guardadas no widget e o desenho continua com as cores de fábrica.
    # O ensurePolished garante que o .qss já foi aplicado.
    try:
        backplot.ensurePolished()
        backplot.path_colors.update({
            'traverse': backplot.traverseColor,
            'feed': backplot.feedColor,
            'arcfeed': backplot.arcfeedColor,
        })
    except Exception as e:
        LOG.warning("Backplot: cores do percurso nao aplicadas: %s", e)

    # Refaz a ferramenta ja' com a bolinha vermelha (ver _toolbit_bolinha):
    # a primeira foi criada antes do remendo existir.
    try:
        backplot.update_tool()
    except Exception as e:
        LOG.warning("Backplot: ferramenta nao refeita: %s", e)

    # Auto-enquadrar nos PROGRAM EXTENTS, mas SO quando o programa e' outro.
    #
    # O slot nativo (setProgramViewWhenLoadingProgram) reenquadra em TODA
    # carga, e salvar no editor recarrega o mesmo arquivo: o operador dava
    # zoom num trecho, salvava, e a vista saltava pro programa inteiro de
    # novo. Aqui o flag nativo fica desligado e o enquadramento e' chamado
    # por nos, so' quando o caminho do arquivo muda.
    try:
        backplot.setProgramViewWhenLoadingProgram(False)
    except Exception:
        pass

    STATUS = getPlugin('status')

    def _enquadrar_programa(tentativa=0):
        """PGM EXT depois que a geometria existe.

        setViewProgram desiste calado enquanto program_bounds_actors estiver
        vazio — e' o que acontece se chamarmos antes do backplot terminar de
        montar o percurso. Dai as tentativas espacadas: ~6 s no total, que da
        folga pra programa grande. Se nunca aparecer (foi o caso no sim sob
        Xvfb, onde o VTK nao monta os atores), desiste sem mexer na vista."""
        try:
            if getattr(backplot, "program_bounds_actors", None):
                backplot.setViewProgram('p')
                return
        except Exception:
            return
        if tentativa < 12:
            QTimer.singleShot(500, lambda: _enquadrar_programa(tentativa + 1))

    arquivo_anterior = {'caminho': None}

    def _ao_trocar_arquivo(caminho=None, *_a, **_k):
        backplot.clearLivePlot()
        anterior = arquivo_anterior['caminho']
        arquivo_anterior['caminho'] = caminho
        if caminho and caminho != anterior:
            # programa NOVO: enquadra. Mesmo arquivo recarregado (salvou no
            # editor, ou recarregou pelo menu): mantem o zoom que estava.
            QTimer.singleShot(300, _enquadrar_programa)

    STATUS.file.notify(_ao_trocar_arquivo)

    state = {'prev': None}

    def on_interp(new_state, *_a, **_k):
        prev = state['prev']
        state['prev'] = new_state
        if prev is None or prev == new_state:
            return
        if prev == linuxcnc.INTERP_IDLE or new_state == linuxcnc.INTERP_IDLE:
            backplot.clearLivePlot()

    STATUS.interp_state.notify(on_interp)


# ── Menus que se ocultam sozinhos (2026-11-01, pedido do Edson) ─────────────
# O menu VISTA do backplot (vtk_control_buttons) e a barra lateral direita
# (side_bar: JOG, status, modos MAN/AUTO/MDI, edicao) ficam recolhidos numa
# alca estreita com o nome em pe, e a tela ganha a largura deles. Um toque na
# alca abre; fecha sozinho 1,5 s depois que o mouse sai ou 6 s sem uso (na
# tela de toque nao ha "mouse saiu"). Cada toque num botao do menu conta como
# uso, entao da para apertar ZOOM ou o JOG varias vezes, e um botao segurado
# (jog continuo) nunca e' recolhido no meio.
#
# 2027-01-01, pedido do Edson: a barra da direita saiu da tela (fica so
# escondida, ver _MENUS_FORA_DA_TELA) e o VISTA ganhou o botao FIXAR: fixado,
# fica aberto e nao fecha sozinho; a alca recolhe e solta. A escolha fica
# gravada e vale na proxima vez que a tela abrir.
class _AlcaMenu(QPushButton):
    """Faixa estreita com o nome em pe. Fundo, borda, cor e fonte vem do .qss
    (QPushButton[alcaMenu=...]); aqui so o texto e a seta.

    lado = de que lado da tela o menu fica: 'esquerda' ou 'direita'."""

    def __init__(self, texto, lado, parent=None):
        super(_AlcaMenu, self).__init__(parent)
        self.setObjectName("alca_" + texto.lower())
        self.setProperty("alcaMenu", lado)
        self.setToolTip(u"Mostrar ou esconder o menu " + texto)
        self.texto, self.lado = texto, lado
        self.aberto = False

    def paintEvent(self, ev):
        super(_AlcaMenu, self).paintEvent(ev)
        from qtpy.QtCore import Qt as _Qt, QRectF
        from qtpy.QtGui import QPainter, QPalette, QFont
        p = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setPen(self.palette().color(QPalette.ButtonText))
        w, h = self.width(), self.height()
        # seta no alto, maior que o texto: aponta para onde o menu vai
        para_direita = self.aberto == (self.lado == "direita")
        seta = QFont(self.font())
        seta.setPixelSize(int(max(self.font().pixelSize(), 12) * 2))
        p.setFont(seta)
        p.drawText(QRectF(0, 4, w, 40), _Qt.AlignCenter,
                   u"›" if para_direita else u"‹")
        p.setFont(self.font())
        p.translate(w / 2.0, h / 2.0)
        p.rotate(-90)
        p.drawText(QRectF(-h / 2.0, -w / 2.0, h, w), _Qt.AlignCenter, self.texto)
        p.end()


class _MenuAutoOcultar(QObject):
    TEMPO_SEM_USO = 6000      # ms aberto sem nenhum toque
    TEMPO_SAIDA = 1500        # ms depois que o mouse sai do menu

    def __init__(self, menu, alca, fixar=None):
        super(_MenuAutoOcultar, self).__init__(menu)
        self.menu, self.alca, self.fixar = menu, alca, fixar
        self.cfg = QSettings("DinoEvo", "MenusTela")
        self.chave = menu.objectName() + "/fixado"
        self.suspenso = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.recolher)
        alca.clicked.connect(self.alternar)
        for w in [menu] + menu.findChildren(QWidget):
            w.installEventFilter(self)
        if fixar is not None:
            fixar.setChecked(self.cfg.value(self.chave, False, type=bool))
            self._texto_fixar()
            fixar.toggled.connect(self._ao_fixar)
        if self.fixado():
            self.abrir()
        else:
            self.recolher()

    def fixado(self):
        return self.fixar is not None and self.fixar.isChecked()

    def _texto_fixar(self):
        self.fixar.setText(u"FIXADO" if self.fixar.isChecked() else u"FIXAR")

    def _ao_fixar(self, ligado):
        self._texto_fixar()
        self.cfg.setValue(self.chave, bool(ligado))
        self._contar(self.TEMPO_SEM_USO)

    def _contar(self, ms):
        """Arma o relogio que recolhe o menu; fixado, ele fica parado."""
        if self.fixado():
            self.timer.stop()
        else:
            self.timer.start(ms)

    def alternar(self):
        if self.menu.isVisible():
            if self.fixado():
                self.fixar.setChecked(False)      # recolher pela alca solta
            self.recolher()
        else:
            self.abrir()

    def abrir(self):
        if self.suspenso:
            return
        self.menu.show()
        self.alca.aberto = True
        self.alca.update()
        self._contar(self.TEMPO_SEM_USO)

    def recolher(self):
        # nao fecha no meio de um toque (botao ainda afundado)
        if any(b.isDown() for b in self.menu.findChildren(QPushButton)):
            self.timer.start(self.TEMPO_SAIDA)
            return
        self.timer.stop()
        self.menu.hide()
        self.alca.aberto = False
        self.alca.update()

    def suspender(self, ligado):
        """Tela cheia de outra aba (GERAR PGM): menu e alca somem juntos e,
        ao sair, voltam recolhidos (ou abertos, se o menu estiver fixado)."""
        self.suspenso = bool(ligado)
        self.timer.stop()
        self.menu.hide()
        self.alca.aberto = False
        self.alca.setVisible(not ligado)
        if not ligado and self.fixado():
            self.abrir()

    def eventFilter(self, obj, ev):
        try:
            if not self.menu.isVisible():
                return False
        except RuntimeError:          # janela fechando: o menu ja foi apagado
            return False
        t = ev.type()
        if t == QEvent.Leave and obj is self.menu:
            self._contar(self.TEMPO_SAIDA)
        elif t in (QEvent.Enter, QEvent.MouseButtonPress, QEvent.MouseButtonRelease,
                   QEvent.HoverMove, QEvent.Wheel):
            self._contar(self.TEMPO_SEM_USO)
        return False


def _layout_que_contem(widget):
    """O layout que tem o widget como item direto (pode estar aninhado
    dentro do layout do pai, caso do side_bar)."""
    pai = widget.parentWidget()
    pendentes = [pai.layout()] if pai is not None and pai.layout() is not None else []
    while pendentes:
        lay = pendentes.pop()
        if lay.indexOf(widget) >= 0:
            return lay
        for i in range(lay.count()):
            filho = lay.itemAt(i).layout()
            if filho is not None:
                pendentes.append(filho)
    return None


# (objectName do menu, nome na alca, lado da tela)
_MENUS_AUTO_OCULTAR = (
    ("vtk_control_buttons", u"VISTA", "esquerda"),
)

# Menus que nao aparecem mais. Ficam escondidos, e nao apagados do .ui, porque
# outras partes usam o que esta dentro deles: o Ctrl+S aciona o botao SALVAR,
# o botao CONT mora no JOG e o MPG e os modos sao botoes ligados ao HAL. Para
# trazer de volta, tire daqui e ponha em _MENUS_AUTO_OCULTAR:
#     ("side_bar", u"MENU", "direita"),
_MENUS_FORA_DA_TELA = ("side_bar",)


class _MenuForaDaTela(object):
    """Mesma chamada do _MenuAutoOcultar para a tela cheia do GERAR PGM: ao
    sair dela o menu continua escondido."""

    def __init__(self, menu):
        self.menu = menu
        menu.hide()

    def suspender(self, ligado):
        self.menu.hide()


def _criar_botao_fixar(menu):
    """Botao FIXAR, na linha do titulo do menu (nao gasta altura)."""
    from qtpy.QtCore import Qt as _Qt, QSize
    from qtpy.QtGui import QIcon
    from qtpy.QtWidgets import QHBoxLayout
    titulo = menu.findChild(QLabel, "label_30")
    lay = menu.layout()
    if titulo is None or lay is None or lay.indexOf(titulo) < 0:
        LOG.warning("Menu VISTA: titulo nao encontrado, sem botao FIXAR")
        return None
    botao = QPushButton(u"FIXAR", menu)
    botao.setObjectName("vista_fixar_button")
    botao.setCheckable(True)
    botao.setFocusPolicy(_Qt.NoFocus)
    botao.setToolTip(u"Deixa o menu VISTA sempre aberto")
    pasta = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "..", "icons")
    icone = QIcon(os.path.join(pasta, "fixar.svg"))
    icone.addFile(os.path.join(pasta, "fixar-ativo.svg"), QSize(),
                  QIcon.Normal, QIcon.On)
    botao.setIcon(icone)
    botao.setIconSize(QSize(20, 20))
    linha = QHBoxLayout()
    linha.setContentsMargins(0, 0, 0, 0)
    pos = lay.indexOf(titulo)
    lay.removeWidget(titulo)
    linha.addWidget(titulo)
    linha.addStretch(1)
    linha.addWidget(botao)
    lay.insertLayout(pos, linha)
    return botao


def _wire_menus_auto_ocultar():
    from qtpy.QtWidgets import QSizePolicy
    for nome, texto, lado in _MENUS_AUTO_OCULTAR:
        menu = None
        for top in QApplication.topLevelWidgets():
            menu = top.findChild(QWidget, nome)
            if menu is not None:
                break
        lay = _layout_que_contem(menu) if menu is not None else None
        if lay is None:
            LOG.warning("Menu %s: %s ou o layout dele nao encontrado", texto, nome)
            continue
        alca = _AlcaMenu(texto, lado, menu.parentWidget())
        alca.setFixedWidth(28)
        alca.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        # entre o menu e o resto da tela: a esquerda do menu do lado direito,
        # na borda (antes) do menu do lado esquerdo
        lay.insertWidget(lay.indexOf(menu), alca)
        fixar = _criar_botao_fixar(menu) if nome == "vtk_control_buttons" else None
        menu._dino_auto_ocultar = _MenuAutoOcultar(menu, alca, fixar)   # ref pro GC
    for nome in _MENUS_FORA_DA_TELA:
        for top in QApplication.topLevelWidgets():
            menu = top.findChild(QWidget, nome)
            if menu is not None:
                menu._dino_auto_ocultar = _MenuForaDaTela(menu)
                break


_G96_D_RE = re.compile(r'G96\b[^;(\n]*?\bD\s*([0-9.]+)', re.IGNORECASE)
_g96_d_lines = []   # paralelos, sorted by line: [(line_num, d_value)]


def _parse_file_for_g96_d(filepath):
    """Varre o NGC carregado e indexa toda linha que tem 'G96 ... D<num>'.
    Usado pra mostrar MAX RPM mesmo quando o programa usa G96 cru (sem o<g96>)."""
    global _g96_d_lines
    _g96_d_lines = []
    if not filepath or not os.path.exists(filepath):
        return
    try:
        with open(filepath, 'r') as f:
            for i, line in enumerate(f, start=1):
                # ignora comentarios (; e parenteses)
                code = line.split(';', 1)[0]
                code = re.sub(r'\([^)]*\)', '', code)
                m = _G96_D_RE.search(code)
                if m:
                    try:
                        _g96_d_lines.append((i, float(m.group(1))))
                    except ValueError:
                        pass
    except Exception as e:
        print("[customs.py] parse G96 D em {} falhou: {}".format(filepath, e))


def _d_from_file(motion_line):
    """Retorna o ultimo D programado em ou antes de motion_line. 0 se nenhum."""
    if not _g96_d_lines or not motion_line:
        return 0.0
    keys = [x[0] for x in _g96_d_lines]
    idx = bisect.bisect_right(keys, motion_line) - 1
    if idx >= 0:
        return _g96_d_lines[idx][1]
    return 0.0


def _wire_speed_readouts():
    """Atualiza os QLabels do painel CUSTOMS (feed_per_unit, feed_unit_per_rev,
    rpm_s_word, css_max_rpm) com o feed/S programados em tempo real."""
    labels = {}
    for top in QApplication.topLevelWidgets():
        for name in ("feed_per_unit", "feed_unit_per_rev",
                     "rpm_s_word", "css_max_rpm"):
            if name in labels:
                continue
            w = top.findChild(QLabel, name)
            if w is not None:
                labels[name] = w
        if len(labels) == 4:
            break
    if not labels:
        return

    STATUS = getPlugin('status')

    def on_file_change(filepath, *_a, **_k):
        _parse_file_for_g96_d(filepath)

    def refresh(*_a, **_k):
        gcodes = STATUS.gcodes.value or ()
        in_g95 = "G95" in gcodes
        in_g96 = "G96" in gcodes
        settings = STATUS.settings.value or (0, 0.0, 0.0)
        feed = settings[1] if len(settings) > 1 else 0.0
        sword = settings[2] if len(settings) > 2 else 0.0
        if "feed_per_unit" in labels:
            labels["feed_per_unit"].setText("---" if in_g95 else "{:.1f}".format(feed))
        if "feed_unit_per_rev" in labels:
            labels["feed_unit_per_rev"].setText("{:.4f}".format(feed) if in_g95 else "---")
        if "rpm_s_word" in labels:
            labels["rpm_s_word"].setText("{:.0f}".format(sword))
        if "css_max_rpm" in labels:
            # Em G97 (RPM fixo) nao ha clamp CSS -> "---".
            # Em G96: prefere D parseado do arquivo (na linha em execucao);
            # fallback pro HAL pin (D setado por o<g96> via M68).
            if in_g96:
                d_file = _d_from_file(STATUS.motion_line.value)
                d_hal = float(_hal_pin_css_d.value or 0.0) if _hal_pin_css_d is not None else 0.0
                d_val = d_file if d_file > 0 else d_hal
                labels["css_max_rpm"].setText("{:.0f}".format(d_val) if d_val > 0 else "---")
            else:
                labels["css_max_rpm"].setText("---")

    STATUS.settings.notify(refresh)
    STATUS.gcodes.notify(refresh)
    STATUS.motion_line.notify(refresh)
    STATUS.file.notify(on_file_change)

    # Parse o arquivo ja carregado (se houver) e dispara refresh inicial.
    current_file = STATUS.file.value
    if current_file:
        _parse_file_for_g96_d(current_file)

    # Poll do HAL pin css-d (motion.analog-out-05 nao gera notify do qtpyvcp).
    css_d_timer = QTimer()
    css_d_timer.timeout.connect(refresh)
    css_d_timer.start(500)
    _wire_speed_readouts._css_d_timer = css_d_timer

    refresh()


def _wire_cycle_start_pulse():
    """Faz o CYCLE START PULSAR (verde claro/escuro) enquanto o programa roda.

    O QSS define SafeCycleStart:disabled[pulse="on"/"off"]; aqui um timer de
    600ms alterna a property 'pulse' (com unpolish/polish pra reavaliar o
    estilo). Roda = interp ocupado E nao pausado. Parado/pausado -> sem pulso."""
    btn = None
    for top in QApplication.topLevelWidgets():
        btn = top.findChild(QPushButton, "cycle_start_button")
        if btn is not None:
            break
    if btn is None:
        return

    STATUS = getPlugin('status')
    state = {'on': False}

    def _set_pulse(value):
        btn.setProperty('pulse', value)
        st = btn.style()
        st.unpolish(btn)
        st.polish(btn)

    def _tick():
        state['on'] = not state['on']
        _set_pulse('on' if state['on'] else 'off')

    timer = QTimer()
    timer.timeout.connect(_tick)

    def _update(*_a, **_k):
        try:
            running = (STATUS.interp_state.value != linuxcnc.INTERP_IDLE
                       and not bool(STATUS.paused.value))
        except Exception:
            running = False
        if running and not timer.isActive():
            timer.start(600)
        elif not running and timer.isActive():
            timer.stop()
            _set_pulse('')   # volta ao estilo base

    STATUS.interp_state.notify(_update)
    STATUS.paused.notify(_update)
    _wire_cycle_start_pulse._timer = timer
    _update()


class _WearAdjustDialog(object):
    """Dialogo NAO-modal pra somar ajuste de desgaste (atalho DESG X/Z).

    Precisa ser nao-modal: QInputDialog e modal de aplicacao e BLOQUEIA os
    cliques no teclado virtual (que e outra janela top-level). Nao-modal +
    posicionado no topo = teclado abre embaixo e funciona (mesmo padrao do
    FindReplaceDialog). Spinbox com locale C: o teclado virtual envia '.' e
    o locale pt_BR rejeitaria (mesma correcao do delegate da tabela)."""

    def __init__(self, parent):
        from qtpy.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout,
                                    QDoubleSpinBox, QPushButton, QLabel)
        from qtpy.QtCore import Qt, QLocale
        self._cb = None
        self._axis = None
        d = QDialog(parent)
        d.setWindowTitle(u"Ajuste de desgaste")
        d.setWindowFlags(d.windowFlags() | Qt.WindowStaysOnTopHint)
        d.setModal(False)                       # <- essencial pro teclado virtual
        d.setMinimumWidth(420)
        lay = QVBoxLayout(d)
        self._label = QLabel(d)
        self._label.setWordWrap(True)
        lay.addWidget(self._label)
        self._spin = QDoubleSpinBox(d)
        self._spin.setDecimals(4)
        self._spin.setRange(-10.0, 10.0)
        self._spin.setValue(0.0)
        self._spin.setLocale(QLocale(QLocale.C))  # aceita '.' do teclado virtual
        self._spin.setMinimumHeight(48)
        self._spin.setAlignment(Qt.AlignCenter)
        lay.addWidget(self._spin)
        row = QHBoxLayout()
        cancel = QPushButton(u"CANCELAR", d)
        ok = QPushButton(u"APLICAR", d)
        for b in (cancel, ok):
            b.setMinimumHeight(48)
            b.setFocusPolicy(Qt.NoFocus)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)
        cancel.clicked.connect(d.hide)
        ok.clicked.connect(self._apply)
        # Enter (fisico ou do teclado virtual) = APLICAR direto.
        self._spin.lineEdit().returnPressed.connect(self._apply)
        self._dlg = d

    def _apply(self):
        # Commita o texto digitado ANTES de ler: os botoes tem NoFocus, entao
        # clicar neles nao gera focus-out e o QDoubleSpinBox ainda nao teria
        # interpretado o texto (value() devolveria o valor antigo/0.0).
        self._spin.interpretText()
        val = float(self._spin.value())
        self._dlg.hide()
        if self._cb is not None and abs(val) > 1e-9:
            self._cb(self._axis, val)

    def open_for(self, axis, tnum, callback):
        from qtpy.QtWidgets import QApplication
        self._axis = axis
        self._cb = callback
        unidade = u" (em DIAMETRO)" if axis == 'x' else u""
        self._label.setText(
            u"T{} - valor a SOMAR ao desgaste {}{}.\nNegativo subtrai.".format(
                tnum, axis.upper(), unidade))
        self._spin.setValue(0.0)
        # topo-centro da tela: teclado virtual abre embaixo sem cobrir
        d = self._dlg
        d.show()
        try:
            screen = QApplication.primaryScreen().availableGeometry()
            d.move(screen.x() + (screen.width() - d.width()) // 2,
                   screen.y() + 20)
            d.raise_()
        except Exception:
            pass
        self._spin.setFocus()      # foco -> teclado numerico virtual aparece
        self._spin.selectAll()


def _wire_tool_wear_info():
    """Botoes 'X n' / 'Z n' (embaixo do campo T): mostram o desgaste
    da ferramenta ATIVA e, ao clicar, abrem um dialogo pra SOMAR um ajuste ao
    desgaste (atalho, sem ir na aba FERRAMENTAS). Mesma semantica incremental
    da tabela: X digitado em DIAMETRO (convertido pra raio no model); Z direto.
    Leitura do tool_wear.json (wear em RAIO; X exibido x2 em G7).
    Cor do numero pela propriedade dinamica 'sinal': branco em zero, verde
    em positivo, vermelho em negativo (regras no styleSheet de cada botao)."""
    btn_x = btn_z = None
    for top in QApplication.topLevelWidgets():
        btn_x = btn_x or top.findChild(QPushButton, "desg_x_btn")
        btn_z = btn_z or top.findChild(QPushButton, "desg_z_btn")
    if btn_x is None and btn_z is None:
        return

    wear_path = os.path.join(os.environ.get('CONFIG_DIR') or '.', 'tool_wear.json')
    STATUS = getPlugin('status')

    def _load_wear():
        try:
            with open(wear_path, 'r') as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _cur_tool():
        try:
            return int(STATUS.tool_in_spindle.value or 0)
        except Exception:
            return 0

    def _mostra(btn, eixo, valor):
        # Arredonda primeiro: o sinal tem que seguir o valor que aparece na tela
        # (com 4 casas, 0.00001 vira zero, e -0.0 nunca pode virar "-0.0000").
        v = round(float(valor), 4)
        if v == 0.0:
            v = 0.0
            sinal = 'zero'
        elif v > 0.0:
            sinal = 'pos'
        else:
            sinal = 'neg'
        btn.setText("{} {:.4f}".format(eixo, v))
        # Repolir o widget custa caro; so quando a cor realmente muda.
        if btn.property("sinal") != sinal:
            btn.setProperty("sinal", sinal)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def refresh(*_a, **_k):
        tnum = _cur_tool()
        w = _load_wear().get(str(tnum), {}) if tnum else {}
        xr = float(w.get('x', 0.0))
        zr = float(w.get('z', 0.0))
        # X em diametro (x2) exceto se estiver em modo raio (G8).
        gcodes = STATUS.gcodes.value or ()
        xw = xr if "G8" in gcodes else xr * 2.0
        if btn_x is not None:
            _mostra(btn_x, 'X', xw)
        if btn_z is not None:
            _mostra(btn_z, 'Z', zr)

    # Dialogo unico, reutilizado (nao-modal -> teclado virtual funciona).
    dialog = _WearAdjustDialog(btn_x or btn_z)

    def _apply_adjust(axis, val):
        # Lookup no momento do clique via _find_tooltable (allWidgets +
        # isinstance) - o findChild por topLevelWidgets falhava em runtime.
        tbl = _find_tooltable()
        adjust = getattr(tbl, "adjustWearAxisCurrentTool", None) if tbl else None
        if adjust is None:
            try:
                getPlugin('notifications').captureMessage(
                    'warn', u"Nao achei a tabela de ferramentas - ajuste nao aplicado.")
            except Exception:
                pass
            return
        ok = adjust(axis, float(val))
        if ok is False:
            try:
                getPlugin('notifications').captureMessage(
                    'warn', u"Ajuste de desgaste nao aplicado (ferramenta invalida?).")
            except Exception:
                pass
        refresh()

    def _adjust(axis):
        tnum = _cur_tool()
        if tnum <= 0:
            try:
                getPlugin('notifications').captureMessage(
                    'warn', u"Nenhuma ferramenta ativa - carregue uma ferramenta (M6) antes.")
            except Exception:
                pass
            return
        dialog.open_for(axis, tnum, _apply_adjust)

    if btn_x is not None:
        btn_x.clicked.connect(lambda _=False: _adjust('x'))
    if btn_z is not None:
        btn_z.clicked.connect(lambda _=False: _adjust('z'))

    STATUS.tool_in_spindle.notify(refresh)
    STATUS.gcodes.notify(refresh)
    # Re-le o JSON periodicamente (auto-save altera o arquivo; sem sinal Qt).
    timer = QTimer()
    timer.timeout.connect(refresh)
    timer.start(1000)
    _wire_tool_wear_info._timer = timer
    refresh()


def _hide_probe_tab():
    """Oculta a aba APALPADOR (probing_tab) da barra de abas principal.

    Usa removeTab, NAO delete: a pagina e todos os widgets de probe continuam
    vivos (so saem da barra), entao as referencias do probe_basic.py
    (self.probe_tab_widget, self.probe_help_widget, etc.) seguem validas e o
    boot nao quebra. Acha o QTabWidget que contem a pagina 'probing_tab' via
    allWidgets (robusto). Reversivel: basta nao agendar a chamada.
    (setTabVisible exigiria Qt>=5.15; removeTab funciona em qualquer versao.)"""
    from qtpy.QtWidgets import QTabWidget
    for tw in QApplication.allWidgets():
        try:
            if not isinstance(tw, QTabWidget):
                continue
            for i in range(tw.count()):
                page = tw.widget(i)
                if page is not None and page.objectName() == "probing_tab":
                    tw.removeTab(i)
                    LOG.info("Aba APALPADOR (probing_tab) ocultada via removeTab")
                    return
        except RuntimeError:
            continue  # widget C++ ja destruido


def _wire_jog_continuous():
    """Adiciona um botao CONT no topo da pilha de incrementos de jog.

    O JogIncrementWidget so mostra incrementos discretos (pula o 0), entao o
    jog fica preso em passo — o modo contínuo e o setting
    'machine.jog.mode-incremental' = False, que nenhum botao ativava.

    CONT (checkable, autoExclusive com os botoes de incremento por serem
    filhos do mesmo widget) ativa contínuo; clicar em qualquer incremento
    volta pra passo. Os botoes de jog X/Z ja existentes passam a mover
    contínuo enquanto segurados."""
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QAbstractButton
    from qtpyvcp.utilities.settings import setSetting

    try:
        from qtpyvcp.widgets.input_widgets.jog_increment import JogIncrementWidget
    except Exception:
        JogIncrementWidget = None

    jw = None
    for w in QApplication.allWidgets():
        try:
            if w.objectName() == "jogincrement" or \
               (JogIncrementWidget is not None and isinstance(w, JogIncrementWidget)):
                jw = w
                break
        except RuntimeError:
            continue
    if jw is None:
        LOG.warning("Jog continuo: JogIncrementWidget nao encontrado")
        return
    if jw.findChild(QAbstractButton, "jog_cont_btn") is not None:
        return  # ja adicionado (evita duplicar em reload)

    lay = jw.layout()
    if lay is None:
        LOG.warning("Jog continuo: layout do JogIncrementWidget ausente")
        return

    try:
        from qtpyvcp.widgets.button_widgets.led_button import LEDButton
        cont = LEDButton(jw)
    except Exception:
        cont = QPushButton(jw)     # fallback: botao comum
    cont.setObjectName("jog_cont_btn")
    cont.setText(u"CONT")
    cont.setCheckable(True)
    cont.setAutoExclusive(True)    # mutuamente exclusivo com os incrementos
    cont.setFocusPolicy(Qt.NoFocus)
    cont.setMinimumSize(50, 42)
    cont.setStyleSheet('QPushButton { font: 14pt "Barlow Condensed SemiBold"; }')
    lay.insertWidget(0, cont)
    try:
        jw.placeLed()              # estiliza o LED do CONT igual aos demais
    except Exception:
        pass

    cont.clicked.connect(
        lambda _=False: setSetting("machine.jog.mode-incremental", False))
    for pair in getattr(jw, "_buttons_by_value", []):
        try:
            pair[0].clicked.connect(
                lambda _=False: setSetting("machine.jog.mode-incremental", True))
        except Exception:
            pass
    LOG.info("Jog continuo: botao CONT adicionado")


def _agente_por_ultimo(tabs):
    """Aba AGENTE IA sempre por ultimo (2026-11-01, pedido do Edson).

    O ProbeBasic cria as abas do usuario na ordem do os.listdir, que muda de
    um sistema de arquivos para outro. Roda antes da numeracao dos atalhos,
    que vale pela posicao da aba."""
    for i in range(tabs.count()):
        w = tabs.widget(i)
        if w is not None and w.objectName() == "AGENTE_IA":
            if i != tabs.count() - 1:
                tabs.tabBar().moveTab(i, tabs.count() - 1)
            return


def _hide_status_tab():
    """Oculta a aba STATUS (2027-01-01, pedido do Edson: ninguem usa).

    Igual ao APALPADOR: removeTab, a pagina continua viva, porque o historico
    de avisos e o USAR TCP P/ M6 moram nela. Sai tambem da lista de aba
    inicial dos AJUSTES. Reversivel: basta nao agendar a chamada."""
    from qtpy.QtWidgets import QTabWidget, QComboBox
    for top in QApplication.topLevelWidgets():
        tabs = top.findChild(QTabWidget, "tabWidget")
        pagina = top.findChild(QWidget, "status_tab")
        if tabs is None or pagina is None or tabs.indexOf(pagina) < 0:
            continue
        i = tabs.indexOf(pagina)
        nome = tabs.tabText(i)
        if tabs.currentIndex() == i:
            tabs.setCurrentIndex(0)
        tabs.removeTab(i)
        combo = top.findChild(QComboBox, "startup_tab_combobox")
        if combo is not None and combo.findText(nome) >= 0:
            combo.removeItem(combo.findText(nome))
        LOG.info("Aba STATUS ocultada via removeTab")
        return


class _PorcentagemNaBarra(QObject):
    """A porcentagem colorida anda dentro do cursor da barra (2027-01-01,
    pedido do Edson: economizar espaco no monitor do torno). O rotulo e' filho
    da barra no .ui; texto e cor continuam vindo das regras dele."""

    def __init__(self, barra, rotulo):
        super(_PorcentagemNaBarra, self).__init__(barra)
        from qtpy.QtCore import Qt as _Qt
        self.barra, self.rotulo = barra, rotulo
        rotulo.setAttribute(_Qt.WA_TransparentForMouseEvents, True)
        barra.valueChanged.connect(self.seguir)
        barra.sliderMoved.connect(self.seguir)
        barra.rangeChanged.connect(self.seguir)
        barra.installEventFilter(self)
        self.seguir()

    def seguir(self, *_a):
        from qtpy.QtWidgets import QStyle, QStyleOptionSlider
        op = QStyleOptionSlider()
        self.barra.initStyleOption(op)
        cursor = self.barra.style().subControlRect(
            QStyle.CC_Slider, op, QStyle.SC_SliderHandle, self.barra)
        r = self.rotulo.rect()
        r.moveCenter(cursor.center())
        self.rotulo.move(r.topLeft())

    def eventFilter(self, obj, ev):
        if ev.type() in (QEvent.Resize, QEvent.Show, QEvent.StyleChange):
            QTimer.singleShot(0, self.seguir)
        return False


def _wire_porcentagem_na_barra():
    from qtpy.QtWidgets import QLabel, QSlider
    for top in QApplication.topLevelWidgets():
        for b, r in (("actionslider_9", "statuslabel_5"),
                     ("actionslider_6", "statuslabel_32"),
                     ("actionslider_7", "statuslabel_22")):
            barra, rotulo = top.findChild(QSlider, b), top.findChild(QLabel, r)
            if barra is not None and rotulo is not None:
                _PorcentagemNaBarra(barra, rotulo)


class _LogoCustoms(QObject):
    """Mascote CyberDino na aba CUSTOMS, a mesma arte e a mesma opacidade do
    backplot. Acompanha o tamanho do espaco livre, sem distorcer."""
    LARGURA_MAX, ALTURA_MAX = 480, 380

    def __init__(self, rotulo):
        super(_LogoCustoms, self).__init__(rotulo)
        from qtpy.QtGui import QPixmap
        self.rotulo = rotulo
        self.arte = QPixmap(os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..", "..", "logo", "cyberdino-simulador.png"))
        if self.arte.isNull():
            LOG.warning("Aba CUSTOMS: logo/cyberdino-simulador.png nao abriu")
            return
        rotulo.installEventFilter(self)
        self.ajustar()

    def ajustar(self):
        from qtpy.QtCore import Qt as _Qt
        from qtpy.QtGui import QPixmap, QPainter
        menor = self.arte.scaled(
            min(self.rotulo.width(), self.LARGURA_MAX),
            min(self.rotulo.height(), self.ALTURA_MAX),
            _Qt.KeepAspectRatio, _Qt.SmoothTransformation)
        if menor.isNull():
            return
        final = QPixmap(menor.size())
        final.fill(_Qt.transparent)
        p = QPainter(final)
        p.setOpacity(0.80)
        p.drawPixmap(0, 0, menor)
        p.end()
        self.rotulo.setPixmap(final)

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Resize:
            self.ajustar()
        return False


def _wire_atalhos_abas():
    """Ctrl+1 ... Ctrl+9 trocam de aba, com o atalho escrito na propria aba.

    O "CTRL+N" NAO entra no texto da aba: vai como um QLabel proprio, preso
    ao lado direito de cada aba (setTabButton). E' o unico jeito de dar cor e
    tamanho diferentes so' a essa parte — o texto de uma aba e' uma string so,
    sem formatacao por pedaco. Azul claro e menor, pra ler como legenda e nao
    competir com o nome.

    O rotulo e' transparente ao mouse: sem isso, um toque bem em cima do
    "CTRL+N" cairia no QLabel e a aba nao trocaria.

    Roda DEPOIS do _hide_probe_tab: o APALPADOR sai com removeTab, entao a
    numeracao precisa ser a das abas que sobraram — a que o operador ve."""
    from qtpy.QtCore import Qt
    from qtpy.QtGui import QKeySequence
    from qtpy.QtWidgets import QShortcut, QTabWidget, QTabBar

    # #A9B0B5 (texto-2 da paleta teal, 2026-10-25): legivel na aba normal e
    # na selecionada (fundo teal #00838F). Antes era #B3E5FC: 8.8:1 na aba normal e 3.3:1 na selecionada (fundo ciano) —
    # o melhor equilibrio entre os azuis do tema para as duas situacoes.
    ETIQUETA_QSS = ('QLabel { color: #A9B0B5; background: transparent;'
                    ' font: 10pt "Barlow Condensed SemiBold"; padding-left: 6px; }')

    tabs = None
    for w in QApplication.allWidgets():
        try:
            if isinstance(w, QTabWidget) and w.objectName() == "tabWidget":
                tabs = w
                break
        except RuntimeError:
            continue          # widget C++ ja destruido
    if tabs is None:
        LOG.warning("Atalhos de aba: tabWidget nao encontrado")
        return

    barra = tabs.tabBar()
    janela = tabs.window()
    _agente_por_ultimo(tabs)
    quantas = min(tabs.count(), 9)          # Ctrl+0 nao entra na sequencia
    for i in range(quantas):
        if barra.tabButton(i, QTabBar.RightSide) is not None:
            continue                        # ja passou por aqui (reload)
        etiqueta = QLabel("CTRL+%d" % (i + 1))
        etiqueta.setStyleSheet(ETIQUETA_QSS)
        etiqueta.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        barra.setTabButton(i, QTabBar.RightSide, etiqueta)
        tabs.setTabToolTip(i, u"%s — atalho Ctrl+%d" % (tabs.tabText(i), i + 1))
        atalho = QShortcut(QKeySequence("Ctrl+%d" % (i + 1)), janela)
        # WindowShortcut: vale com a janela em foco e continua sujeito ao
        # filtro do editor de G-code, que engole atalhos durante a digitacao
        atalho.setContext(Qt.WindowShortcut)
        atalho.activated.connect(lambda _i=i, _t=tabs: _t.setCurrentIndex(_i))
    LOG.info("Atalhos de aba: Ctrl+1 a Ctrl+%d", quantas)


def _wire_posicao_salva():
    """Referencia sozinho quando ha posicao salva da sessao anterior.

    O salva_posicao.py grava a posicao nos home_jointN.inc, e o INI os le
    por #INCLUDE. Com eles o referenciamento e' IMEDIATO: nao move nada, so'
    assume que o eixo esta onde ficou (manual 2.9, 4.5.6.14). Entao nem faz
    sentido obrigar o operador a apertar REFERENCIAR — a maquina liga como
    se nunca tivesse sido desligada.

    So' age quando o .inc ativo e' do tipo "posicao salva"
    (HOME_SEARCH_VEL = 0). Se alguem rodou o referenciar_na_chave.sh, o
    arquivo volta a ter busca na chave e aqui ninguem mexe: o operador
    referencia na mao, como sempre.

    Ver "19 - Posicao persistente sem referenciar" no cofre."""
    from qtpyvcp.actions import machine_actions

    cfg = os.environ.get('CONFIG_DIR') or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    prefixo = "sim_" if "sim" in (os.environ.get('INI_FILE_NAME') or "").lower() else ""
    inc = os.path.join(cfg, prefixo + "home_joint0.inc")
    salvo = os.path.join(cfg, prefixo + "posicao_salva.json")

    try:
        texto = io.open(inc, encoding="utf-8").read()
    except (IOError, OSError):
        LOG.info("Posicao salva: %s nao existe, referenciamento normal", inc)
        return
    if not re.search(r"^HOME_SEARCH_VEL\s*=\s*0+(\.0*)?\s*$", texto, re.M):
        LOG.info("Posicao salva: .inc esta no modo chave, nao referencio sozinho")
        # Se a chave foi armada de proposito (botao ou script), lembra o
        # operador do ultimo passo da rotina — senao ele liga a maquina
        # achando que ja esta referenciada.
        marca = os.path.join(cfg, prefixo + "chave_armada.marca")
        if os.path.exists(marca):
            try:
                getPlugin('notifications').captureMessage(
                    'info',
                    u"Referenciamento NA CHAVE armado. Ligue a maquina e "
                    u"aperte REF ALL: os eixos vao procurar o fim de curso. "
                    u"Depois disso a posicao volta a ser salva sozinha.")
                os.remove(marca)
            except Exception:
                pass
        return

    quando = posicao = None
    try:
        dados = json.load(io.open(salvo, encoding="utf-8"))
        quando = dados.get("salvo_em")
        posicao = dados.get("posicao")
    except Exception:
        pass

    STATUS = getPlugin('status')
    feito = {'ok': False}

    def _referenciar(*_a, **_k):
        """Quando a maquina liga e os eixos nao estao referenciados."""
        if feito['ok']:
            return
        try:
            if not STATUS.enabled.value:
                return
            if all(STATUS.homed.value or []):
                feito['ok'] = True
                return
            feito['ok'] = True
            machine_actions.home.all()
            if posicao:
                texto_pos = "  ".join("%s %.3f" % (k.upper(), v)
                                      for k, v in sorted(posicao.items()))
            else:
                texto_pos = "da sessao anterior"
            getPlugin('notifications').captureMessage(
                'info',
                u"Posicao restaurada: {} (salva em {}). "
                u"Confira antes de usinar; pra referenciar na chave rode "
                u"referenciar_na_chave.sh.".format(texto_pos, quando or "?"))
            LOG.info("Posicao salva: referenciado automaticamente em %s", texto_pos)
        except Exception as e:
            LOG.warning("Posicao salva: nao consegui referenciar sozinho: %s", e)

    STATUS.enabled.notify(_referenciar)
    QTimer.singleShot(2000, _referenciar)   # caso ja esteja ligada no boot


def _wire_referenciar_na_chave(aba):
    """Botao REFERENCIAR NA CHAVE da aba CUSTOMS.

    O modo de referenciamento vem do INI, que so' e' lido no boot — nao da
    pra trocar com o LinuxCNC no ar (o modulo de homing padrao nao expoe
    isso em pino HAL; o homecomp e' so um molde pra compilar em C). Entao o
    botao ARMA a chave para a proxima vez que o LinuxCNC subir, e oferece
    reiniciar na hora.

    Quem escreve nos .inc e' sempre o salva_posicao.py — aqui so' se cria a
    bandeira. Se o botao escrevesse direto, o encerramento regravaria a
    posicao por cima e desarmaria sozinho."""
    from qtpy.QtWidgets import QMessageBox

    botao = aba.findChild(QPushButton, "referenciar_chave_btn")
    rotulo = aba.findChild(QLabel, "referencia_estado")
    if botao is None:
        return

    cfg = os.environ.get('CONFIG_DIR') or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    prefixo = "sim_" if "sim" in (os.environ.get('INI_FILE_NAME') or "").lower() else ""
    inc = os.path.join(cfg, prefixo + "home_joint0.inc")
    modo_arq = os.path.join(cfg, prefixo + "modo_referenciamento.txt")
    salvo = os.path.join(cfg, prefixo + "posicao_salva.json")

    def _registra(texto):
        try:
            with open(os.path.join(cfg, prefixo + "log_referenciamento.txt"),
                      "a") as fh:
                fh.write("%s  botao       %s\n"
                         % (__import__("time").strftime("%Y-%m-%d %H:%M:%S"),
                            texto))
        except Exception:
            pass

    def _modo():
        """('salva'|'chave', texto pro rotulo)"""
        try:
            texto = io.open(inc, encoding="utf-8").read()
        except (IOError, OSError):
            return "chave", u"Modo: chave (sem posicao salva)"
        if not re.search(r"^HOME_SEARCH_VEL\s*=\s*0+(\.0*)?\s*$", texto, re.M):
            return "chave", u"Modo: busca na CHAVE no proximo boot"
        quando = "?"
        try:
            quando = json.load(io.open(salvo, encoding="utf-8")).get("salvo_em", "?")
        except Exception:
            pass
        return "salva", u"Modo: posicao salva ({})".format(quando)

    def _atualiza_rotulo():
        if rotulo is not None:
            rotulo.setText(_modo()[1])

    def _clicou():
        """Arma na hora, SEM dialogo.

        Tinha um QMessageBox perguntando se queria reiniciar. Numa interface
        em tela cheia o modal pode abrir ATRAS da janela: o operador clica,
        parece que nada aconteceu, e o clique fica preso esperando uma
        resposta que ninguem ve. Agora o botao faz, e quem avisa e' o rotulo
        + a notificacao, que aparecem por cima sem travar nada."""
        _registra("clicado (modo atual: %s)" % _modo()[0])
        try:
            if getPlugin('status').interp_state.value != linuxcnc.INTERP_IDLE:
                _registra("recusado: interpretador nao esta em IDLE")
                getPlugin('notifications').captureMessage(
                    'warn', u"Termine ou pare o programa antes de armar o "
                            u"referenciamento na chave.")
                return
        except Exception:
            pass

        if not _arma_e_confirma():
            _registra("FALHOU ao armar (arquivos nao mudaram)")
            getPlugin('notifications').captureMessage(
                'error', u"Nao consegui armar o referenciamento na chave. "
                         u"Feche o LinuxCNC e rode ./referenciar_na_chave.sh")
            return

        _atualiza_tudo()
        _registra("ARMADO: modo agora e' %s" % _modo()[0])
        LOG.info("Referenciar na chave: armado pelo botao da aba CUSTOMS")
        getPlugin('notifications').captureMessage(
            'info', u"Referenciamento NA CHAVE armado. Aperte REINICIAR "
                    u"AGORA (ou feche e abra o LinuxCNC) e depois REF ALL.")

    def _arma_e_confirma():
        """Escreve DIRETO os moldes da chave e o estado. Sem repasse.

        A versao anterior criava uma bandeira e esperava o salva_posicao.py
        atender. Dependia de tempo e falhou duas vezes na maquina (04/10): o
        encerramento gravava a posicao por cima e o pedido sumia calado.
        Agora quem escreve e' quem foi clicado, e o componente OBEDECE o
        arquivo de estado — ele rele esse arquivo antes de cada gravacao,
        inclusive na de saida."""
        try:
            for n in (0, 1):
                molde = os.path.join(cfg, "home_chave_joint%d.inc" % n)
                destino = os.path.join(cfg, prefixo + "home_joint%d.inc" % n)
                conteudo = io.open(molde, encoding="utf-8").read()
                tmp = destino + ".tmp"
                with io.open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(conteudo)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, destino)
            with io.open(modo_arq, "w", encoding="utf-8") as fh:
                fh.write(u"chave\n")
                fh.flush()
                os.fsync(fh.fileno())
            io.open(os.path.join(cfg, prefixo + "chave_armada.marca"),
                    "w", encoding="utf-8").write(u"botao\n")
        except Exception as e:
            QMessageBox.critical(aba, u"Referenciar na chave",
                                 u"Nao consegui armar: {}".format(e))
            return False
        # confere no disco: o que vale e' o que o INI vai ler no boot
        return _modo()[0] == "chave"

    def _reinicia():
        """Sobe de novo assim que o LinuxCNC atual terminar de sair."""
        import subprocess
        # INI_FILE_NAME aponta pro .expanded (o LinuxCNC resolve os #INCLUDE
        # num arquivo gerado e passa ELE adiante). Reiniciar com o expandido
        # fazia a sessao nova subir com os valores CONGELADOS da expansao
        # anterior — a chave era armada e ignorada. Volta pro INI original.
        ini = os.environ.get('INI_FILE_NAME') or ""
        if ini.endswith(".expanded"):
            ini = ini[:-len(".expanded")]
        try:
            subprocess.Popen(
                ["/bin/bash", "-c",
                 'for i in $(seq 1 90); do pgrep -x linuxcncsvr >/dev/null '
                 '|| break; sleep 1; done; sleep 3; exec linuxcnc "$0"', ini],
                start_new_session=True)
            QApplication.quit()
        except Exception as e:
            LOG.warning("Nao consegui reiniciar o LinuxCNC: %s", e)

    reiniciar = aba.findChild(QPushButton, "reiniciar_linuxcnc_btn")
    if reiniciar is not None:
        reiniciar.clicked.connect(lambda: (_registra("reiniciar pedido"),
                                           _reinicia()))

    def _atualiza_tudo():
        _atualiza_rotulo()
        if reiniciar is not None:
            # so' deixa reiniciar quando ha o que aplicar no boot
            reiniciar.setEnabled(_modo()[0] == "chave")

    botao.clicked.connect(_clicou)
    _atualiza_tudo()
    # o rotulo le o estado real de tempos em tempos: o modo tambem muda pelo
    # referenciar_na_chave.sh, de fora da interface
    relogio = QTimer(aba)
    relogio.timeout.connect(_atualiza_tudo)
    relogio.start(5000)
    aba._dino_relogio_referencia = relogio


def _wire_procurar_gcode():
    """PROCURAR M30 e busca livre, ao lado do PROCURAR M6.

    Reaproveita o que o ProbeBasic ja faz com o M6: le o texto do editor,
    junta as linhas que casam e, a cada toque, vai pra proxima — rolando e
    destacando pelo scroll_to_line_in_gcode da propria janela.

    A busca e' por trecho, sem diferenciar maiusculas: 'g76' acha 'G76' e
    'T03' acha a linha da troca. Mesma regra do M6 do ProbeBasic, que
    tambem casa por pedaco.

    Liga tambem o F6 no PROCURAR M6 (botao que ja existia). O atalho CLICA
    o botao em vez de refazer a busca por fora: assim o F6 e o dedo andam
    pela MESMA lista de trocas — apertar F6 depois de tocar o botao vai pra
    proxima M6, nao de volta pra primeira."""
    from qtpy.QtWidgets import QLineEdit

    janela = editor = None
    for top in QApplication.topLevelWidgets():
        ed = top.findChild(GcodeTextEdit, "gcodetextedit_2") \
            or top.findChild(GcodeTextEdit, "gcodetextedit")
        if ed is not None:
            janela, editor = top, ed
            break
    if editor is None:
        LOG.warning("Procurar no G-code: editor nao encontrado")
        return

    btn_m6 = btn_m30 = campo = btn_texto = None
    for top in QApplication.topLevelWidgets():
        btn_m6 = btn_m6 or top.findChild(QPushButton, "find_m6_button")
        btn_m30 = btn_m30 or top.findChild(QPushButton, "find_m30_button")
        campo = campo or top.findChild(QLineEdit, "find_texto_edit")
        btn_texto = btn_texto or top.findChild(QPushButton, "find_texto_button")

    onde = {}          # termo -> qual ocorrencia mostrar no proximo toque

    def _avisar(texto, tipo='info'):
        try:
            getPlugin('notifications').captureMessage(tipo, texto)
        except Exception:
            pass

    def procurar(termo, avisar_linha=True):
        termo = (termo or "").strip()
        if not termo:
            return
        alvo = termo.upper()
        linhas = [n for n, l in enumerate(editor.toPlainText().split("\n"), 1)
                  if alvo in l.upper()]
        if not linhas:
            _avisar(u"Nao achei '%s' no programa." % termo, 'warn')
            onde.pop(alvo, None)
            return
        i = onde.get(alvo, 0) % len(linhas)
        onde[alvo] = (i + 1) % len(linhas)
        linha = linhas[i]
        try:
            janela.scroll_to_line_in_gcode(linha)
        except Exception as e:
            LOG.warning("Procurar: nao rolei ate a linha %s: %s", linha, e)
        # mesmo campo que o PROCURAR M6 alimenta: fica escondido, mas e' de
        # onde o EXEC. DA LINHA tira o numero
        num = janela.findChild(QWidget, "run_from_line_Num")
        if num is not None and hasattr(num, "setText"):
            num.setText(str(linha))
        if avisar_linha:
            _avisar(u"'%s': linha %d  (%d de %d)" % (termo, linha, i + 1, len(linhas)))

    if btn_m30 is not None:
        # sem o aviso "linha N": o editor já rola até o M30 (2026-10-25).
        # Se não houver M30 no programa, o aviso de "não achei" continua.
        btn_m30.clicked.connect(lambda: procurar("M30", avisar_linha=False))
    if btn_texto is not None and campo is not None:
        btn_texto.clicked.connect(lambda: procurar(campo.text()))
    if campo is not None:
        # ENTER tambem procura: no teclado virtual e' como se fecha o campo
        campo.returnPressed.connect(lambda: procurar(campo.text()))

    # F6 = PROCURAR M6. Esta livre nesta maquina: o LinuxCNC usa F1 (E-STOP),
    # F2 (ligar), F7 (neblina) e F8 (refrigerante), mas nao o F6.
    from qtpy.QtCore import Qt
    from qtpy.QtGui import QKeySequence
    from qtpy.QtWidgets import QShortcut
    alvo_f6 = btn_m6.click if btn_m6 is not None else (lambda: procurar("M6"))
    atalho_f6 = QShortcut(QKeySequence("F6"), janela)
    # WindowShortcut: vale com a janela em foco, igual aos Ctrl+1..9
    atalho_f6.setContext(Qt.WindowShortcut)
    atalho_f6.activated.connect(alvo_f6)
    janela._dino_atalho_f6 = atalho_f6     # segura a referencia
    if btn_m6 is not None:
        btn_m6.setToolTip(u"Procurar a proxima troca de ferramenta (M6) — F6")
    LOG.info("Procurar no G-code: M30, busca livre e F6 (M6) ligados")


def _limpar_avisos():
    """Tira da tela todos os avisos empilhados do qtpyvcp.

    Eles sobem como pop-ups no canto superior direito, ate cinco, e cada um
    so' sai clicando no X dele. Cinco avisos = cinco cliques, bem na hora
    em que o operador menos tem tempo.

    Limpa TODOS os tipos, erro incluido: quem mandou limpar foi o operador,
    apertando RESET. As mensagens do LinuxCNC continuam gravadas na lista
    da aba STATUS.

    Chamada de dois lugares: o PARAR da tela (filtro de evento) e o botao
    RESET do painel (GPIO.022, pelo pino dino_painel.limpar-avisos)."""
    try:
        painel = getPlugin('notifications').notification_dispatcher
    except Exception as e:
        LOG.warning("Limpar avisos: sem painel de avisos: %s", e)
        return
    if painel is None:
        return
    quantas = 0
    for msg in list(getattr(painel, "activeMessages", [])):
        try:
            painel.mainLayout.removeWidget(msg)
            msg.setParent(None)
            msg.deleteLater()
            quantas += 1
        except RuntimeError:
            pass              # widget C++ ja destruido
    painel.activeMessages = []
    painel.nMessages = 0
    try:
        painel.adjustSize()
        painel.hide()
    except RuntimeError:
        pass
    if quantas:
        LOG.info("RESET: %d aviso(s) tirado(s) da tela", quantas)


class _LimpaAvisosNoReset(QObject):
    """Ve o toque no PARAR mesmo quando ele esta desabilitado.

    O PARAR e' um ActionButton: o qtpyvcp o desabilita quando nao ha
    programa rodando, e botao desabilitado NAO emite `clicked`. So' que e'
    exatamente nessa hora — maquina parada, avisos na tela — que o operador
    aperta o RESET. Ligar em `clicked` deixava o botao mudo justamente no
    caso que interessa (conferido no sim: clicked=0, filtro=1).

    Um filtro de eventos no proprio botao continua vendo o MouseButtonPress
    nos dois estados. O evento segue o caminho normal depois (return False),
    entao o abortar nativo nao e' atrapalhado."""

    def __init__(self, botao, limpar):
        super(_LimpaAvisosNoReset, self).__init__(botao)
        self._limpar = limpar

    def eventFilter(self, obj, event):
        try:
            if event.type() == QEvent.MouseButtonPress:
                self._limpar()
        except Exception:
            LOG.exception("RESET: falha limpando os avisos")
        return False


def _wire_reset_limpa_mensagens():
    """PARAR (o RESET deste painel) tira da tela os avisos empilhados.

    As mensagens do qtpyvcp sobem como pop-ups no canto superior direito, e
    cada uma so' sai clicando no X dela. Cinco avisos seguidos viram cinco
    cliques — e e' justamente quando a maquina acusou alguma coisa que o
    operador nao esta' com tempo pra isso.

    O PARAR e' o RESET do conjunto INICIAR / PAUSA / PARAR, e num CNC o
    RESET e' quem limpa a linha de mensagem. Entao ele passa a fazer as
    duas coisas: aborta o programa (acao nativa, intacta) e limpa a tela.

    Limpa TODOS os tipos, erro incluido: foi o operador que apertou RESET.
    As mensagens do LinuxCNC continuam gravadas na lista da aba STATUS."""
    botao = None
    for top in QApplication.topLevelWidgets():
        botao = botao or top.findChild(QPushButton, "stop_button")
    if botao is None:
        LOG.warning("RESET limpa avisos: botao PARAR nao encontrado")
        return

    filtro = _LimpaAvisosNoReset(botao, _limpar_avisos)
    botao.installEventFilter(filtro)
    botao._dino_limpa_avisos = filtro       # segura a referencia
    LOG.info("RESET (PARAR) tambem limpa os avisos da tela")


class _QuebraRessonancia(QObject):
    """Quadro QUEBRA RESSONANCIA da CUSTOMS: % e tempo do loop, guardados
    entre sessoes, estado e aviso quando o inversor nao acompanha."""

    # Rampa do inversor de 0 ao maximo da marcha: P0-17/P0-18 da nota
    # "20 - Parametros VFD 9600". Mudou no inversor, mude aqui.
    RAMPA_INVERSOR_S = 10.0
    ROSCAS = (330, 331, 760)
    CORES = {"off": ("qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1, "
                     "stop: 0 #68717A, stop: 1 #4B5158)", "#FFFFFF"),
             "on": ("#00838F", "#FFFFFF"),
             "espera": ("#FFC107", "#101114")}

    def __init__(self, tab):
        super(_QuebraRessonancia, self).__init__(tab)
        self.tab = tab
        self.stat = linuxcnc.stat()
        self.cfg = QSettings("DinoEvo", "QuebraRessonancia")
        self._speed = None          # ultimo S (ou D do G96) visto
        self._mov = 0               # leituras com movimento desde entao
        self._prog = None           # (arquivo, mtime) ja lido
        self._antes_rosca = frozenset()
        self._cor = None
        for spin, chave in ((tab.quebra_pct, "pct"), (tab.quebra_tempo, "tempo")):
            try:
                spin.setValue(float(self.cfg.value(chave, spin.value())))
            except (TypeError, ValueError):
                pass
            spin.setKeyboardTracking(False)     # so' vale o numero terminado
            # ponto ou virgula, seja qual for o idioma do computador
            loc = QLocale.c()
            loc.setNumberOptions(QLocale.OmitGroupSeparator
                                 | QLocale.RejectGroupSeparator)
            spin.setLocale(loc)
            spin.installEventFilter(self)
            spin.editingFinished.connect(lambda s=spin: QTimer.singleShot(
                0, s.lineEdit().deselect))
            spin.valueChanged.connect(self._ajustes)
        tab.quebra_pct_menos.clicked.connect(tab.quebra_pct.stepDown)
        tab.quebra_pct_mais.clicked.connect(tab.quebra_pct.stepUp)
        tab.quebra_tempo_menos.clicked.connect(tab.quebra_tempo.stepDown)
        tab.quebra_tempo_mais.clicked.connect(tab.quebra_tempo.stepUp)
        # stepUp/stepDown deixam o numero selecionado em azul
        for bt, spin in ((tab.quebra_pct_menos, tab.quebra_pct),
                         (tab.quebra_pct_mais, tab.quebra_pct),
                         (tab.quebra_tempo_menos, tab.quebra_tempo),
                         (tab.quebra_tempo_mais, tab.quebra_tempo)):
            bt.clicked.connect(lambda _=False, s=spin: s.lineEdit().deselect())
        self._em_rosca = True       # ate' a primeira leitura, nao liga
        tab.quebra_estado.clicked.connect(self._toque)
        self._ajustes()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._ciclo)
        self.timer.start(100)

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.KeyPress and ev.text() == ",":
            obj.lineEdit().insert(".")
            return True
        return False

    def _ajustes(self, *_a):
        pct, tempo = self.tab.quebra_pct.value(), self.tab.quebra_tempo.value()
        self.cfg.setValue("pct", pct)
        self.cfg.setValue("tempo", tempo)
        if _hal_quebra is not None:
            _hal_quebra['amplitude'] = pct / 100.0
            _hal_quebra['frequencia'] = 1.0 / tempo

    def _toque(self, *_a):
        """Toque no estado: liga ou desliga (2027-01-01, pedido do Edson).

        Escreve no mesmo sinal do M103 e do M105, entao valem as mesmas
        regras do HAL: arvore parada fica armado, e M5, PARAR, emergencia, fim
        do programa e rosca desligam. Com rosca em andamento nao liga."""
        if _hal_quebra is None:
            return
        ligar = not _hal_quebra['ligada']
        if ligar and self._em_rosca:
            LOG.info("Quebra ressonancia: toque ignorado, rosca em andamento")
            return
        try:
            # o modulo hal do 2.9 nao escreve em sinal: mesmo halcmd do M103
            import subprocess
            subprocess.run(['halcmd', 'sets', 'quebra-ligada',
                            '1' if ligar else '0'], check=True, timeout=2,
                           capture_output=True)
        except Exception as e:
            LOG.error("Quebra ressonancia: o toque nao funcionou: %s", e)

    def _ciclo(self):
        if _hal_quebra is None:
            self._mostra("off", "SEM HAL", "", "")
            return
        try:
            self.stat.poll()
            rosca, teto = self._rosca(), self._teto()
        except Exception as e:
            # sem ler o status nao da' pra saber da rosca nem do D: suspende
            LOG.warning("Quebra ressonancia: status nao lido: %s", e)
            rosca, teto = True, _SEM_TETO
        _hal_quebra['rpm-max'], _hal_quebra['rpm-min'] = teto, -teto
        _hal_quebra['rosca'] = rosca
        self._em_rosca = rosca
        # maquina desligada: o HAL segura desligado, entao o botao apaga
        self.tab.quebra_estado.setEnabled(bool(self.stat.enabled))
        self._tela(bool(_hal_quebra['ligada']), bool(_hal_quebra['ativa']),
                   rosca, teto, bool(_hal_quebra['trava']))

    def _teto(self):
        """RPM que a variacao nao pode passar: o D do G96.

        O 'speed' do status e' o S no G97 e o D no G96, e muda na hora. Ja' o
        G96 so' aparece em 'gcodes' quando comeca um movimento. Enquanto nao
        ha' certeza, o teto e' o proprio 'speed': varia so' para baixo.

        Nunca fica abaixo do comando original (override acima de 100%): um
        teto menor que o pedido seguraria a velocidade atingida e o avanco."""
        st = self.stat
        speed = abs(float(st.spindle[0]['speed']))
        # G96 com D igual ao S anterior nao muda o 'speed': parou, recomeca
        if speed != self._speed or not st.motion_type:
            self._speed, self._mov = speed, 0
        else:
            self._mov += 1
        parado = st.interp_state == linuxcnc.INTERP_IDLE
        if 960 in st.gcodes or not (parado or self._mov >= 3):
            pedido = abs(float(_hal.get_value('spindle.0.speed-out')))
            return min(max(speed, pedido), _SEM_TETO)
        return _SEM_TETO

    def _rosca(self):
        """Rosca em andamento ou a proxima coisa que o programa vai fazer."""
        st = self.stat
        if any(g in st.gcodes for g in self.ROSCAS):
            return True
        if st.task_mode != linuxcnc.MODE_AUTO \
                or st.interp_state == linuxcnc.INTERP_IDLE:
            return False
        try:
            prog = (st.file, os.path.getmtime(st.file))
        except OSError:
            return False            # a trava do HAL continua valendo
        if prog != self._prog:
            self._prog = prog
            with open(st.file, errors="replace") as arq:
                self._antes_rosca = self._linhas_antes_da_rosca(arq)
        return st.motion_line in self._antes_rosca

    @staticmethod
    def _linhas_antes_da_rosca(linhas):
        """Numeros das linhas de aproximacao (sem corte) antes de cada rosca,
        ate 10, para a rotacao ja' estar firme quando o passe comecar."""
        marcadas, livres, corte = set(), [], False
        for n, linha in enumerate(linhas, 1):
            linha = re.sub(r"\([^)]*\)|;.*|\s", "", linha).upper()
            gs = [float(g) for g in re.findall(r"G(\d+\.?\d*)", linha)]
            if any(g in (33.0, 33.1, 76.0) for g in gs):
                marcadas.update(livres[-10:])
                marcadas.add(n)
                livres, corte = [], False
                continue
            for g in gs:
                if g in (0.0, 1.0, 2.0, 3.0):
                    corte = g != 0.0
            if corte and re.search(r"[XZUW][-+.\d\[#]", linha):
                livres = []
            else:
                livres.append(n)
        return frozenset(marcadas)

    def _tela(self, ligada, ativa, rosca, teto, trava=False):
        p = self.tab.quebra_pct.value() / 100.0
        tempo = self.tab.quebra_tempo.value()
        rpm = abs(float(_hal_pin_speed_in.value)) if _hal_pin_speed_in is not None else 0.0
        try:
            sel = self.tab.gear_selector
            marcha = float(sel.GEARS[sel._combo.currentIndex()][1])
        except Exception:
            marcha = 2360.0
        rpm = min(rpm, marcha)
        cor, estado = "off", "DESLIGADO"
        if ativa:
            cor, estado = "on", "LIGADO"
        elif ligada and rosca:
            cor, estado = "espera", "TRAVADO: ROSCA"
        elif ligada:
            cor, estado = "espera", "ESPERANDO A ARVORE"
        elif trava:
            self._mostra("espera", "TRAVADO: ROSCA", "",
                         "DEPOIS DA ROSCA, LIGUE DE NOVO")
            return
        if rpm < 1.0:
            self._mostra(cor, estado, "", "")
            return
        topo = min(rpm * (1 + p), marcha, teto)
        base = rpm * (1 - p)
        faixa = "S{:.0f}:  {:.0f} A {:.0f} RPM".format(rpm, base, topo)
        minimo = 2.0 * (topo - base) * self.RAMPA_INVERSOR_S / marcha
        aviso = ""
        if tempo < minimo - 0.05:
            aviso = "O INVERSOR PRECISA DE UNS {:.1f} S NESTA ROTACAO".format(minimo)
        elif topo < rpm * (1 + p) - 0.5:
            aviso = "LIMITADO PELA ROTACAO MAXIMA ({:.0f})".format(topo)
        self._mostra(cor, estado, faixa, aviso)

    def _mostra(self, cor, estado, faixa, aviso):
        t = self.tab
        for lb, txt in ((t.quebra_estado, estado), (t.quebra_faixa, faixa),
                        (t.quebra_aviso, aviso)):
            if lb.text() != txt:
                lb.setText(txt)
        if cor != self._cor:
            self._cor = cor
            t.quebra_estado.setStyleSheet(
                'QPushButton {{ background: {}; color: {}; border-radius: 12px; '
                'border: 1px solid #68717A; border-bottom: 3px solid #2E343C; '
                'font: 22pt "Barlow Condensed SemiBold"; }} '
                'QPushButton:pressed {{ border: 3px solid #FFFFFF; }} '
                'QPushButton:disabled {{ background: #3A4047; color: #A9B0B5; '
                'border: 1px solid #2E343C; }}'.format(*self.CORES[cor]))


def _wire_quebra_ressonancia(tab):
    tab._quebra = _QuebraRessonancia(tab)


def _wire_sem_jog_teclado():
    """Desliga o jog pelas setas do teclado (e PageUp/PageDown).

    Decisão do operador em 2026-10-25: a máquina só anda pelos botões do
    painel e pelo volante, nunca pelo teclado, para não mover sem querer.

    O jog por teclado do qtpyvcp vem do INI ([DISPLAY] KEYBOARD_JOG = true,
    com KEYBOARD_JOG_SAFETY_OFF = true, ou seja, sem precisar de Ctrl). O INI
    não se edita em casa, então o desligamento fica aqui: o VCPMainWindow lê
    o INI uma vez e guarda em _keyboard_jog; com "false" o keyPressEvent e o
    keyReleaseEvent dele ignoram as setas."""
    from qtpyvcp.widgets.form_widgets.main_window import VCPMainWindow
    for top in QApplication.topLevelWidgets():
        if isinstance(top, VCPMainWindow):
            top._keyboard_jog = "false"
            LOG.info("Jog pelo teclado desligado (setas nao movem a maquina)")
            return
    LOG.warning("Jog pelo teclado: VCPMainWindow nao encontrado, setas "
                "continuam movendo a maquina")


def _caixa_alta_na_barlow():
    """Caixa alta em todo texto da Barlow Condensed (2026-10-25).

    A Bebas Kai, fonte antiga do tema, só tem maiúsculas: tudo na tela saía
    em caixa alta sem ninguém pedir. A Barlow tem minúsculas, então textos
    como "Peças" ou o "procurar..." do campo de busca apareciam misturados.
    O QSS não tem text-transform; a capitalização vai na fonte de cada
    widget e sobrevive aos repolish do qtpyvcp, porque o QSS só troca
    família, tamanho e peso. Editores de texto ficam de fora: o G-code
    aparece como está no arquivo."""
    from qtpy.QtGui import QFont
    from qtpy.QtWidgets import QPlainTextEdit, QTextEdit
    n = 0
    for w in QApplication.allWidgets():
        try:
            if isinstance(w, (QPlainTextEdit, QTextEdit)):
                continue
            w.ensurePolished()
            f = w.font()
            if f.family().startswith('Barlow Condensed') \
                    and f.capitalization() != QFont.AllUppercase:
                f.setCapitalization(QFont.AllUppercase)
                w.setFont(f)
                n += 1
        except RuntimeError:
            continue          # widget C++ ja destruido
    LOG.info("Caixa alta: %d widgets com Barlow", n)


class UserTab(QWidget):
    def __init__(self, parent=None):
        super(UserTab, self).__init__(parent)
        ui_file = os.path.splitext(os.path.basename(__file__))[0] + ".ui"
        uic.loadUi(os.path.join(os.path.dirname(__file__), ui_file), self)
        self._logo_customs = _LogoCustoms(self.customs_logo)
        # Wirear depois do event loop comecar (main window ja estara montada)
        QTimer.singleShot(0, _wire_gcode_top_buttons)
        QTimer.singleShot(0, _wire_edit_mode)
        QTimer.singleShot(0, _wire_auto_clear_backplot)
        QTimer.singleShot(0, _wire_menus_auto_ocultar)
        QTimer.singleShot(0, _wire_speed_readouts)
        QTimer.singleShot(0, _start_spindle_controller)
        QTimer.singleShot(0, lambda: _wire_quebra_ressonancia(self))
        QTimer.singleShot(0, _wire_touch_off_wear_clear)
        QTimer.singleShot(0, _wire_offset_zero_wear_clear)
        QTimer.singleShot(0, _wire_tool_wear_info)
        QTimer.singleShot(0, _wire_cycle_start_pulse)
        QTimer.singleShot(0, _hide_probe_tab)
        QTimer.singleShot(0, _hide_status_tab)
        QTimer.singleShot(0, _wire_porcentagem_na_barra)
        QTimer.singleShot(0, _wire_jog_continuous)
        # depois do _hide_probe_tab: a numeracao segue as abas visiveis
        QTimer.singleShot(0, _wire_atalhos_abas)
        QTimer.singleShot(0, _wire_posicao_salva)
        QTimer.singleShot(0, lambda: _wire_referenciar_na_chave(self))
        QTimer.singleShot(0, _wire_procurar_gcode)
        QTimer.singleShot(0, _wire_reset_limpa_mensagens)
        QTimer.singleShot(0, _start_painel_manual)
        QTimer.singleShot(0, _wire_sem_jog_teclado)
        # por ultimo: pega tambem os widgets criados pelos _wire_ acima; a
        # segunda passada alcanca o que aparece depois (abas montadas tarde)
        QTimer.singleShot(0, _caixa_alta_na_barlow)
        QTimer.singleShot(3000, _caixa_alta_na_barlow)
