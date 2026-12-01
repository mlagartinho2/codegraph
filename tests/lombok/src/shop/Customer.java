package shop;

import lombok.Data;

@Data
public class Customer {
    private final String id;
    private String name;
    private boolean active;

    public String label() {
        return id + ": " + name;
    }
}
