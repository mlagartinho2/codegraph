package shop;

public class App {
    public static void main(String[] args) {
        Customer alice = new Customer("c1");
        alice.setName("Alice");
        OrderService service = new OrderService(id -> alice);
        service.place(alice.getId(), new Address());
        System.out.println(alice.isActive() + " " + alice.label());
    }
}
