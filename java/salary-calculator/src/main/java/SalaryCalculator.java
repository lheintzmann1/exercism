public class SalaryCalculator {
    public static final double BASE_SALARY = 1000.00;
    public static final double MAX_SALARY = 2000.00;

    public double salaryMultiplier(int daysSkipped) {
        double mult = daysSkipped >= 5 ? 0.85 : 1.0;
        return mult;
    }

    public int bonusMultiplier(int productsSold) {
        int mult = productsSold >= 20 ? 13 : 10;
        return mult;
    }

    public double bonusForProductsSold(int productsSold) {
        return productsSold * bonusMultiplier(productsSold);
    }

    public double finalSalary(int daysSkipped, int productsSold) {
        double fSalary = BASE_SALARY * salaryMultiplier(daysSkipped) + bonusForProductsSold(productsSold);
        return fSalary >= MAX_SALARY ? MAX_SALARY : fSalary;
    } 
}
