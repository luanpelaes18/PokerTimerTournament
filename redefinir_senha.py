"""redefinir_senha.py — troca a senha de um usuário direto pelo terminal.

Serve para o caso em que o próprio Admin esqueceu a senha e, por isso, não
consegue entrar na tela Configuração para redefini-la (decisão 3 do plano).
Quem tem acesso ao terminal do servidor já tem acesso ao banco, então isso
não abre nenhuma porta nova.

Uso (na pasta do projeto, com o ambiente virtual ativado):
    python redefinir_senha.py              -> lista os usuários
    python redefinir_senha.py NOME         -> pede a nova senha de NOME

A senha é digitada com getpass, que não mostra o que está sendo digitado.
Todos os logins abertos daquele usuário são encerrados depois da troca.
"""

import getpass
import sys

import auth
import db


def main():
    """Lê os argumentos, confere se o usuário existe, pede a senha duas vezes
    e grava o hash novo. Devolve o código de saída do programa (0 = deu certo)."""
    db.inicializar()  # garante que as tabelas existem, mesmo num banco novo
    con = db.conectar()
    try:
        if len(sys.argv) < 2:
            usuarios = db.listar_usuarios(con)
            if not usuarios:
                print("Nenhum usuário cadastrado. Abra o app no navegador para criar o administrador.")
                return 0
            print("Usuários cadastrados:")
            for u in usuarios:
                print(f"  {u['username']} ({u['role']})")
            print("\nUso: python redefinir_senha.py NOME")
            return 0

        nome = sys.argv[1]
        usuario = db.buscar_usuario_por_nome(con, nome)
        if usuario is None:
            print(f"Usuário '{nome}' não encontrado. Rode sem argumentos para ver a lista.")
            return 1

        senha = getpass.getpass(f"Nova senha para {usuario['username']}: ")
        confirmacao = getpass.getpass("Repita a nova senha: ")
        if senha != confirmacao:
            print("As senhas não conferem. Nada foi alterado.")
            return 1
        if len(senha) < auth.TAMANHO_MINIMO_SENHA:
            print(f"A senha precisa ter pelo menos {auth.TAMANHO_MINIMO_SENHA} caracteres. Nada foi alterado.")
            return 1

        db.definir_senha_usuario(con, usuario["id"], auth.gerar_hash_senha(senha))
        db.apagar_sessoes_do_usuario(con, usuario["id"])
        print(f"Senha de {usuario['username']} alterada. Os logins abertos desse usuário foram encerrados.")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
