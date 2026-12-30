import java.util.List;

public class TestTrack {

    public static void race(RemoteControlCar car) {
        car.drive();
        return;
    }

    public static List<ProductionRemoteControlCar> getRankedCars(List<ProductionRemoteControlCar> cars) {
        cars.sort(null);
        return cars;
    }
}
