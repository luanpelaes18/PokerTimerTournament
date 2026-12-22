"""auth.py — tudo que é segurança do login, separado do resto do app.py.

Visão geral do fluxo (ver também o diagrama do plano de login):
1. Login: o navegador manda usuário + senha. conferir_senha() compara a senha
   digitada com o hash (PBKDF2) guardado no banco.
2. Se bater, criar_sessao() gera um token aleatório, guarda o SHA-256 dele na
   tabela sessions e devolve o token "cru", que vai para um cookie HttpOnly.
3. Em toda requisição seguinte o navegador manda esse cookie sozinho.
   usuario_atual() lê o cookie, procura a sessão e descobre quem é e qual o papel.
4. As rotas protegidas usam exigir_gerente / exigir_admin (dependências do
   FastAPI): se não há login → 401; se o papel não basta → 403.
"""

import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException, Request, Response

import db

# Nome do cookie que guarda o token de sessão no navegador.
NOME_COOKIE = "sessao"

# Quanto tempo um login dura sem precisar digitar a senha de novo (decisão 2
# do plano: 30 dias, pra não pedir senha toda hora no celular do gerente).
DURACAO_SESSAO = timedelta(days=30)

# Tamanho mínimo de senha aceito ao criar usuário ou trocar senha.
TAMANHO_MINIMO_SENHA = 6

# Parâmetros do PBKDF2-HMAC-SHA256, o algoritmo de hash de senha usado aqui.
# Ele repete o SHA-256 ITERACOES vezes: 600 mil é a recomendação atual da
# OWASP e leva ~0,15 s por tentativa. Rápido para quem digita a senha uma vez,
# caro para quem tenta milhões de senhas. (O scrypt seria outra boa opção, mas
# o Python que vem no macOS usa a LibreSSL, que não oferece hashlib.scrypt;
# o PBKDF2 funciona em qualquer instalação de Python.)
ALGORITMO = "pbkdf2_sha256"
ITERACOES = 600_000

# Limite de tentativas de login (por endereço IP): depois de MAX_FALHAS senhas
# erradas seguidas, aquele IP espera SEGUNDOS_BLOQUEIO antes de tentar de novo.
MAX_FALHAS = 5
SEGUNDOS_BLOQUEIO = 60

# falhas_por_ip: { "192.168.1.30": [timestamp, timestamp, ...] } — horários das
# senhas erradas recentes de cada IP. Fica só na memória do processo: se o
# servidor reiniciar, o contador zera (aceitável para uso doméstico).
falhas_por_ip = {}


# ------------------------------------------------------------------ senhas --

def gerar_hash_senha(senha: str) -> str:
    """Transforma a senha num texto que pode ser guardado no banco sem revelar
    a senha. O "sal" é um valor aleatório diferente para cada usuário: duas
    pessoas com a mesma senha ficam com hashes diferentes, e tabelas prontas
    de senhas comuns não servem. O número de iterações vai junto no texto
    salvo para que, se um dia ITERACOES aumentar, as senhas antigas continuem
    conferindo. Formato: "pbkdf2_sha256$<iterações>$<sal hex>$<hash hex>"."""
    sal = secrets.token_bytes(16)
    resumo = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), sal, ITERACOES)
    return f"{ALGORITMO}${ITERACOES}${sal.hex()}${resumo.hex()}"


def conferir_senha(senha: str, guardado: str) -> bool:
    """Refaz o hash da senha digitada usando o MESMO sal e o mesmo número de
    iterações que foram guardados e compara com o hash salvo.
    hmac.compare_digest compara em tempo constante (não para no primeiro
    caractere diferente), o que impede descobrir o hash medindo quanto tempo
    a comparação demora."""
    try:
        algoritmo, iteracoes, sal_hex, resumo_hex = guardado.split("$")
        iteracoes = int(iteracoes)
    except ValueError:
        return False
    if algoritmo != ALGORITMO:
        return False
    tentativa = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), bytes.fromhex(sal_hex), iteracoes)
    return hmac.compare_digest(tentativa.hex(), resumo_hex)


def validar_senha_nova(senha: str):
    """Recusa senha curta demais (erro 400 com código traduzível no front)."""
    if len(senha or "") < TAMANHO_MINIMO_SENHA:
        raise HTTPException(400, "senha_curta")


# ----------------------------------------------------------------- sessões --

def _hash_token(token: str) -> str:
    """SHA-256 do token. O banco guarda só isso; o token cru existe apenas no
    cookie do navegador. Aqui não precisa de PBKDF2 porque o token já é
    aleatório e longo (não dá para "chutar" como uma senha)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def criar_sessao(con, user_id: str) -> str:
    """Cria um login novo para o usuário e devolve o token cru (que vai para o
    cookie). secrets.token_urlsafe(32) = 32 bytes aleatórios seguros."""
    token = secrets.token_urlsafe(32)
    expira = (datetime.now(timezone.utc) + DURACAO_SESSAO).isoformat()
    db.apagar_sessoes_vencidas(con)  # aproveita para limpar logins velhos
    db.gravar_sessao(con, _hash_token(token), user_id, expira)
    return token


def gravar_cookie(response: Response, token: str):
    """Coloca o token no cookie da resposta.
    - httponly: o JavaScript da página não consegue ler (protege contra roubo
      do token por script malicioso).
    - samesite="lax": o navegador não manda o cookie em formulários enviados
      a partir de outros sites (protege contra CSRF).
    - secure=False: o app roda em HTTP na rede local; com HTTPS seria True."""
    response.set_cookie(
        NOME_COOKIE, token,
        max_age=int(DURACAO_SESSAO.total_seconds()),
        httponly=True, samesite="lax", secure=False, path="/",
    )


def apagar_cookie(response: Response):
    """Manda o navegador esquecer o cookie de sessão (usado no logout)."""
    response.delete_cookie(NOME_COOKIE, path="/")


def token_da_requisicao(request: Request) -> Optional[str]:
    """Lê o token cru do cookie da requisição (None se não houver)."""
    return request.cookies.get(NOME_COOKIE)


def hash_token_da_requisicao(request: Request) -> Optional[str]:
    """Hash do token do cookie — como a sessão é identificada no banco."""
    token = token_da_requisicao(request)
    return _hash_token(token) if token else None


def usuario_atual(request: Request) -> Optional[dict]:
    """Descobre quem fez a requisição: {"id", "username", "role"} ou None se
    não houver login válido. Sessão vencida é apagada na hora."""
    token = token_da_requisicao(request)
    if not token:
        return None
    con = db.conectar()
    try:
        sessao = db.buscar_sessao(con, _hash_token(token))
        if sessao is None:
            return None
        if sessao["expires_at"] < datetime.now(timezone.utc).isoformat():
            db.apagar_sessao(con, sessao["token_hash"])
            return None
        return {"id": sessao["user_id"], "username": sessao["username"], "role": sessao["role"]}
    finally:
        con.close()


# ------------------------------------------------------ limite de tentativas --

def segundos_bloqueado(ip: str) -> int:
    """Quantos segundos esse IP ainda precisa esperar (0 = pode tentar).
    Só contam as falhas dos últimos SEGUNDOS_BLOQUEIO segundos."""
    agora = time.time()
    recentes = [t for t in falhas_por_ip.get(ip, []) if agora - t < SEGUNDOS_BLOQUEIO]
    falhas_por_ip[ip] = recentes
    if len(recentes) < MAX_FALHAS:
        return 0
    return int(SEGUNDOS_BLOQUEIO - (agora - recentes[0])) + 1


def registrar_falha(ip: str):
    """Anota mais uma senha errada para esse IP."""
    falhas_por_ip.setdefault(ip, []).append(time.time())


def limpar_falhas(ip: str):
    """Login certo: zera o contador de erros desse IP."""
    falhas_por_ip.pop(ip, None)


# ------------------------------------------------- dependências do FastAPI --
# Uma "dependência" é uma função que o FastAPI roda ANTES da rota. Se ela
# levanta HTTPException, a rota nem chega a rodar. Uso em app.py:
#   @app.post("/api/timer/play", dependencies=[Depends(auth.exigir_gerente)])
# ou, quando a rota precisa saber quem é o usuário:
#   async def rota(usuario: dict = Depends(auth.exigir_gerente)): ...

def exigir_papel(papel_minimo: str):
    """Fábrica de dependências: devolve uma função que exige login com papel
    igual ou acima de papel_minimo (a ordem vem de db.PAPEIS_VALIDOS:
    gerente < admin). 401 = sem login; 403 = logado, mas sem permissão."""
    nivel_minimo = db.PAPEIS_VALIDOS.index(papel_minimo)

    def dependencia(request: Request) -> dict:
        usuario = usuario_atual(request)
        if usuario is None:
            raise HTTPException(401, "nao_autenticado")
        if db.PAPEIS_VALIDOS.index(usuario["role"]) < nivel_minimo:
            raise HTTPException(403, "sem_permissao")
        return usuario

    return dependencia


# As duas dependências usadas pelas rotas de app.py.
exigir_gerente = exigir_papel("gerente")  # Gerente ou Admin
exigir_admin = exigir_papel("admin")      # só Admin
