package shop;

import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;

@Slf4j
@RequiredArgsConstructor
public class OrderService {
    private final Customers customers;
    private int placed;

    public Order place(String customerId, Address to) {
        Customer c = customers.find(customerId);
        LOG.info("placing an order for {}", c.getName());
        c.setActive(true);
        placed++;
        return Order.builder().id(c.getId()).quantity(1).shipTo(to).build();
    }

    public String city(Address a) {
        a.setCity(a.getCity().trim());
        return a.getStreet() + ", " + a.getCity();
    }
}
