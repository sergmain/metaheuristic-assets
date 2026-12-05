package greeter;

/**
 * The greeter command: prints one greeting line for the name given as its first command-line argument.
 *
 * Synthetic source of NRVV project PYVERIF1 - one observable behaviour, so a RECOVERY of it yields one requirement
 * for the Python CRITERIA -> TEST_AUTHOR -> IMPLEMENTATION -> VERIFICATION re-test.
 */
public final class Greeter {

    private Greeter() {
    }

    public static void main(String[] args) {
        System.out.println("Hello, " + args[0] + "!");
    }
}
