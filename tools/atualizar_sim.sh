#!/usr/bin/env bash
# Poe esta pasta na versao mais nova da interface do torno. O atalho do notebook chama isto antes
# de abrir a simulacao (~/abrir-torno-sim.sh). So para simulacao: NAO usar no torno.
#
# Versao escolhida: a de teste, se estiver a frente da main; senao, a main.
# Nada e apagado: arquivo seu que estiver no caminho vai para ~/torno-antes/<data>, e commit seu
# que nao esteja no GitHub ganha um branch guardado-<data>. Posicao, ferramentas e desgaste ficam como estao.
# Se nao der para atualizar, avisa e sai: a simulacao abre com a versao que ja esta aqui.
TESTE=origin/claude/project-thread-l6ssto
export GIT_TERMINAL_PROMPT=0

avisar() {
  echo "[atualizar] $1"
  command -v notify-send >/dev/null && notify-send "Torno EVO" "$1" 2>/dev/null
}

principal() {
  cd "$(dirname "${BASH_SOURCE[0]}")/.." || return 1
  local alvo=origin/main data guarda f
  if pgrep -x linuxcncsvr >/dev/null 2>&1; then
    avisar "LinuxCNC aberto: nao atualizei."
    return 1
  fi
  data=$(date +%Y%m%d-%H%M%S); guarda="$HOME/torno-antes/$data"

  # destino escrito por extenso: funciona tambem em clone que so conhece uma branch
  local m="+refs/heads/main:refs/remotes/origin/main" t="+refs/heads/${TESTE#origin/}:refs/remotes/$TESTE"
  if ! timeout 40 git fetch -q origin "$m" "$t" && ! timeout 40 git fetch -q origin "$m"; then
    avisar "Nao consegui baixar do GitHub. Abrindo a versao $(git log -1 --format=%h)."
    return 1
  fi
  if git rev-parse -q --verify "$TESTE" >/dev/null && git merge-base --is-ancestor origin/main "$TESTE"; then
    alvo=$TESTE
  fi
  if [ "$(git rev-parse HEAD)" = "$(git rev-parse "$alvo")" ]; then
    avisar "Ja esta na versao mais nova: $(git log -1 --format='%h %s')"
    return 0
  fi

  # commits daqui que nao estao no GitHub
  [ -n "$(git rev-list -1 HEAD --not --remotes)" ] && git branch "guardado-$data" HEAD

  # so os arquivos que a versao nova muda E que estao diferentes aqui
  while IFS= read -r -d '' f; do
    [ -e "$f" ] || [ -L "$f" ] || continue
    if git ls-files --error-unmatch -- "$f" >/dev/null 2>&1; then
      git diff --quiet HEAD -- "$f" && continue
      mkdir -p "$guarda/$(dirname "$f")" && cp -a "$f" "$guarda/$f" && git checkout -q HEAD -- "$f" || return 1
    else
      mkdir -p "$guarda/$(dirname "$f")" && mv "$f" "$guarda/$f" || return 1
    fi
    echo "[atualizar] guardado em $guarda/$f"
  done < <(git diff -z --name-only --no-renames HEAD "$alvo")

  if ! git checkout -q --no-track -B sim-atual "$alvo"; then
    avisar "A atualizacao parou. Mande uma foto deste terminal."
    git status --short | head -20
    return 1
  fi
  # o que a simulacao grava e o daqui
  for f in sim_home_joint0.inc sim_home_joint1.inc tool.tbl tool_wear.json offset_wear.json parts_count.txt; do
    [ -f "$guarda/$f" ] && cp -a "$guarda/$f" "$f"
  done
  avisar "Atualizado para $(git log -1 --format='%h %s')"
}

principal "$@"
