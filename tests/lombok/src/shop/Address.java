package shop;

import lombok.Getter;
import lombok.Setter;

public class Address {
    @Getter
    private String street;

    @Getter @Setter
    private String city;
}
