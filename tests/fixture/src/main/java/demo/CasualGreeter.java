package demo;

public class CasualGreeter implements Greeter {
    @Override
    public String greet(String name) {
        return "Hi " + name;
    }
}
