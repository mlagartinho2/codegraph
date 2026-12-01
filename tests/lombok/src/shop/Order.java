package shop;

import lombok.Builder;

@Builder
public class Order {
    private String id;
    private int quantity;
    private Address shipTo;
}
