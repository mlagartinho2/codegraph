package app;

import org.springframework.web.bind.annotation.*;

// Generated-API style: mappings live on the interface, the controller implements it.
@RequestMapping("/api")
public interface ItemApi {
    @GetMapping("/items/{id}")
    String get(int id);
}
