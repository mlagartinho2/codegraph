package app;

import org.springframework.data.repository.RepositoryDefinition;

// Declared by annotation instead of extending Repository.
@RepositoryDefinition(domainClass = Item.class, idClass = Long.class)
public interface LegacyItemRepository {
    Item save(Item item);
}
