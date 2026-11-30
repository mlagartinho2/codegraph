package demo;

import java.util.List;

public class App {
    private final Greeter greeter;
    private int counter;
    String lastMessage;

    public App(Greeter greeter) {
        this.greeter = greeter;
    }

    public void run(List<String> names) {
        for (String n : names) {
            counter++;
            lastMessage = greeter.greet(n);
        }
        names.forEach(this::log);
    }

    public String formalOnly(String name) {
        return new FormalGreeter().greet(name);
    }

    private void log(String s) {
        System.out.println(counter + " " + s);
    }

    public void reset() {
        this.counter = 0;
    }
}
