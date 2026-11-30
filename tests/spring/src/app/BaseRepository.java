package app;

import org.springframework.data.repository.CrudRepository;
import org.springframework.data.repository.NoRepositoryBean;

// Generic intermediate: not a repository itself, fixes the ID type for its subinterfaces.
@NoRepositoryBean
public interface BaseRepository<T> extends CrudRepository<T, Long> {}
