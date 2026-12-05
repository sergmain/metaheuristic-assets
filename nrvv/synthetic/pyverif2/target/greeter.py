class Greeter:
    @staticmethod
    def main(args):
        name = args[0] if args else "World"
        print(f"Hello, {name}!")


if __name__ == "__main__":
    import sys

    Greeter.main(sys.argv[1:])
