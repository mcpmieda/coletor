import argparse

def main(argv=None):
    parser = argparse.ArgumentParser(description="Coletor da frequência do Smecel para o Ecossistema Escolar.")
    parser.add_argument("--safe-removal", action="store_true", help="Remove a chave e solicita a retirada somente deste dispositivo; preserva pasta e configurações.")
    parser.add_argument("--background", action="store_true", help="Abre ao lado do relógio, sem mostrar a janela (início com o Windows).")
    args = parser.parse_args(argv)
    if args.safe_removal:
        from .safe_removal import run
        return run()
    from .desktop import run_desktop
    run_desktop(background=args.background)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
